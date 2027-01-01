from celery import shared_task
from django.utils import timezone
from django.core.cache import cache
from django.db import transaction
import logging
import json
import math
import re
from datetime import datetime, timedelta
from base64 import b64decode
from cryptography.exceptions import InvalidKey
from asgiref.sync import async_to_sync
from typing import Optional, Dict, Any, Tuple
from .models import (
    VOICE_STATUS_MARKER,
    VOICE_TRANSCRIPTION_FAILED_MARKER,
    Message,
    Chatroom,
    ModerationBatch,
    UserModerationStatus,
    Reminder,
    DocumentUpload,
    RoomContext,
    RoomNote,
    DailySummary,
)
from .kazi_messages import (
    ORIGIN_NUDGE,
    ORIGIN_REMINDER,
    KaziMessageError,
    broadcast_kazi_message,
    encrypt_content_for_room,
    encrypt_for_room,
    persist_kazi_message,
    room_cipher,
)
from .room_access import is_here
from .room_people import hold_rooms
from orchestration.llm_client import get_llm_client, extract_json
from orchestration.memory_state import is_private_fact
from django.contrib.auth import get_user_model
import os
import traceback
from django.conf import settings

logger = logging.getLogger(__name__)
User = get_user_model()
_HF_IMPORT_ERROR_LOGGED = False
_OPENAI_IMPORT_ERROR_LOGGED = False


def _get_hf_client_cls():
    global _HF_IMPORT_ERROR_LOGGED
    try:
        from huggingface_hub import InferenceClient
        return InferenceClient
    except ImportError:
        if not _HF_IMPORT_ERROR_LOGGED:
            logger.warning("huggingface_hub not installed. AI features disabled.")
            _HF_IMPORT_ERROR_LOGGED = True
        return None


def _get_openai_module():
    global _OPENAI_IMPORT_ERROR_LOGGED
    try:
        import openai
        return openai
    except ImportError:
        if not _OPENAI_IMPORT_ERROR_LOGGED:
            logger.warning("openai not installed. Voice features disabled.")
            _OPENAI_IMPORT_ERROR_LOGGED = True
        return None


@shared_task(bind=True, max_retries=3, default_retry_delay=60, ignore_result=True)
def moderate_message_batch(self, batch_id):
    """
    Process a batch of messages for moderation using HF API
    """
    InferenceClient = _get_hf_client_cls()
    if not InferenceClient:
        logger.error("HuggingFace not available")
        return {"error": "HF not installed"}

    try:
        batch = ModerationBatch.objects.get(id=batch_id)

        # Check if already processed
        if batch.status == 'processed':
            return {"status": "already_processed"}

        batch.status = 'processing'
        batch.save()

        logger.info(f"Processing moderation batch {batch_id}")

        # Initialize HF client
        hf_token = os.environ.get('HF_API_TOKEN', '')
        InferenceClient(token=hf_token if hf_token else None)

        flagged_messages = []

        # Get messages from batch
        message_ids = json.loads(batch.message_ids)
        messages = Message.objects.filter(id__in=message_ids)

        logger.info(f"Moderating {len(messages)} messages")

        for msg in messages:
            # Skip if already moderated
            cache_key = f"moderated:{msg.id}"
            if cache.get(cache_key):
                continue

            try:
                # Get message content (need to decrypt)
                json.loads(msg.content)

                # For now, we'll moderate based on message metadata
                # In production, you'd decrypt in a secure context

                # === REAL HF MODERATION ===
                # Use a simple approach: check if content exists and basic length
                # Real implementation would decrypt and check actual text

                # Placeholder check (replace with actual decryption + moderation)
                is_toxic = False
                reason = None

                # You can add actual HF moderation call here:
                # Example (if you had plaintext):
                # result = client.text_classification(
                #     text=plaintext,
                #     model="unitary/toxic-bert"
                # )
                # is_toxic = result[0]['label'] == 'toxic' and result[0]['score'] > 0.7

                # For now, flag based on message patterns (demo mode)
                # This will be replaced when we add decryption context

                if is_toxic:
                    flagged_messages.append({
                        'message_id': msg.id,
                        'user_id': msg.member.User.id,
                        'reason': reason or 'toxic_content'
                    })

                    # Update user flag count
                    user_status, created = UserModerationStatus.objects.get_or_create(
                        user=msg.member.User,
                        room=batch.room,
                        defaults={'flag_count': 0, 'is_muted': False}
                    )
                    user_status.flag_count += 1

                    # Auto-mute after threshold
                    flag_threshold = getattr(settings, 'MODERATION_FLAG_THRESHOLD', 3)
                    if user_status.flag_count >= flag_threshold:
                        user_status.is_muted = True
                        user_status.muted_at = timezone.now()

                    user_status.save()

                    logger.warning(f"Message {msg.id} flagged. User {msg.member.User.username} now has {user_status.flag_count} flags")

                # Mark as moderated
                cache.set(cache_key, True, 86400)  # 24h cache

            except Exception as e:
                logger.error(f"Error moderating message {msg.id}: {e}")
                continue

        # Update batch status
        batch.status = 'processed'
        batch.flagged_count = len(flagged_messages)
        batch.processed_at = timezone.now()
        batch.save()

        logger.info(f"Batch {batch_id} processed: {len(message_ids)} messages, {len(flagged_messages)} flagged")

        return {
            'batch_id': batch_id,
            'total': len(message_ids),
            'flagged': len(flagged_messages),
            'details': flagged_messages
        }

    except ModerationBatch.DoesNotExist:
        logger.error(f"Batch {batch_id} not found")
        return {"error": "batch_not_found"}
    except Exception as e:
        logger.error(f"Error in moderate_message_batch: {e}")
        logger.error(traceback.format_exc())
        # Retry on failure
        raise self.retry(exc=e)


@shared_task(ignore_result=True)
def process_pending_batches():
    """
    Periodic task to process batches that haven't been processed
    Runs via Celery Beat (frequency controlled by MODERATION_FLUSH_SECONDS)

    Feature-gated: Only runs if workspace has moderation_enabled=True
    """
    # Skip in DEBUG mode
    if settings.DEBUG:
        return {"queued": 0, "skipped": "DEBUG mode"}

    pending_batches = ModerationBatch.objects.filter(
        status='pending',
        created_at__lte=timezone.now() - timezone.timedelta(minutes=5)
    )

    count = 0
    skipped = 0

    for batch in pending_batches:
        # Check if the room owner's workspace has moderation enabled
        try:
            # Get workspace from first participant
            participant = batch.room.participants.first()
            if not participant:
                logger.warning(f"Batch {batch.id}: No participants in room {batch.room.id}")
                skipped += 1
                continue

            user = participant.member
            workspace = user.workspace

            # Skip moderation if not enabled for this workspace
            if not workspace.should_moderate():
                logger.debug(f"Batch {batch.id}: Moderation disabled for {workspace.name} ({workspace.plan})")
                skipped += 1
                continue

            # Queue the moderation task
            moderate_message_batch.delay(batch.id)
            count += 1
        except Exception as e:
            logger.error(f"Error checking workspace for batch {batch.id}: {e}")
            skipped += 1
            continue

    logger.info(f"Moderation: queued {count}, skipped {skipped} (disabled by workspace)")
    return {"queued": count, "skipped": skipped}


def speech_to_text(openai, audio, **options) -> str:
    # The setting names the chat endpoint; without this the client would read it as its base address.
    base_url = settings.OPENAI_BASE_URL.rstrip("/").removesuffix("/responses")
    client = openai.OpenAI(api_key=os.environ.get('OPENAI_API_KEY'), base_url=base_url, **options)
    return client.audio.transcriptions.create(
        model=os.environ.get("STT_MODEL", "gpt-transcribe") or "gpt-transcribe",
        file=audio,
        prompt="Kazi",  # else "Hey Kazi" is written down as "Hey Cassie", and nobody answers
    ).text


def announce_transcript(room_id, message_id, text) -> None:
    from channels.layers import get_channel_layer

    from .stream_protocol import send_group_sync

    frame = {"type": "voice_transcription_ready", "message_id": message_id, "transcript": text}
    try:
        # Bounded: in the web process this holds the one thread that all database work shares.
        if not send_group_sync(get_channel_layer(), f"chat_{room_id}", frame, room_id=room_id):
            raise ConnectionError("the room was not told")
    except Exception as exc:  # the text is saved already; a reload shows it
        logger.warning("Voice note %s was not shown live: %s", message_id, type(exc).__name__)


def keep_transcript(room, message, text) -> None:
    """Save the text, encrypted, as the note's content and show it in the room."""
    encrypted = encrypt_for_room(room, {
        "content": text,
        "timestamp": str(message.timestamp),
        "voice": True,
    })
    if encrypted is None:
        raise RuntimeError("voice transcription could not be encrypted")

    message.content = json.dumps(encrypted)
    message.voice_transcript = VOICE_STATUS_MARKER
    message.save(update_fields=["content", "voice_transcript"])
    announce_transcript(room.id, message.id, text)


@shared_task(bind=True, max_retries=3, ignore_result=True)
def transcribe_voice_note(self, message_id):
    """Turn a user's voice note into text with OpenAI."""
    try:
        message = Message.objects.get(id=message_id)
        if not message.audio_url:
            return "No audio URL found"

        # Confine the stored audio URL to MEDIA_ROOT before touching the disk.
        media_root = os.path.realpath(settings.MEDIA_ROOT)
        file_path = os.path.realpath(os.path.join(media_root, message.audio_url))
        if not file_path.startswith(media_root + os.sep) or not os.path.isfile(file_path):
            logger.warning("Voice note path rejected for message %s", message.id)
            return "Invalid audio path"

        room = message.chatroom_set.first()
        if room is None:
            return "No room found"

        openai = _get_openai_module()
        if not openai:
            return "OpenAI not installed"

        with open(file_path, "rb") as audio_file:
            text = speech_to_text(openai, audio_file)
        keep_transcript(room, message, text)
        return text
    except Exception as e:
        logger.error(f"Transcription error: {e}")
        if (
            self.max_retries is not None
            and self.request.retries >= self.max_retries
        ):
            try:
                Message.objects.filter(id=message_id).update(
                    voice_transcript=VOICE_TRANSCRIPTION_FAILED_MARKER
                )
            except Exception:
                logger.exception("Could not record voice transcription failure")
        raise self.retry(exc=e)


@shared_task(bind=True, max_retries=1, default_retry_delay=300, ignore_result=True)
def generate_voice_response(self, message_id):
    """Speak a saved reply with the voice service set by ``TTS_*``."""
    try:
        if not getattr(settings, "AI_VOICE_ENABLED", True):
            return {"status": "skipped", "reason": "disabled"}

        message = Message.objects.get(id=message_id)
        if message.has_ai_voice:
            return {"status": "skipped", "reason": "already_generated"}

        if message.timestamp and (timezone.now() - message.timestamp) > timedelta(hours=1):
            return {"status": "skipped", "reason": "stale"}

        room = message.chatroom_set.first()
        if room:
            participants = list(room.participants.select_related('User__profile'))
            if participants:
                prefs = []
                for member in participants:
                    profile = getattr(member.User, "profile", None) if member else None
                    settings_json = profile.notification_preferences if profile and profile.notification_preferences else {}
                    prefs.append(bool(settings_json.get("ai_voice_enabled", False)))
                if prefs and not any(prefs):
                    return {"status": "skipped", "reason": "disabled_by_users"}

        text = message.content
        if isinstance(text, str) and '"data"' in text and '"nonce"' in text:
            cipher = _get_room_cipher(room) if room else None
            text = _decrypt_message_content(message, cipher) or ""

        text = (text or "").strip()
        if not text:
            return {"status": "skipped", "reason": "empty_text"}

        from orchestration.connectors.tts_connector import TTSConnector
        speech = async_to_sync(TTSConnector().make_speech)({"text": text, "format": "mp3"})
        if speech["status"] != "success":
            reason = speech.get("reason", "failed")
            if reason in ("not_configured", "model_missing", "limit_reached"):
                logger.warning("No spoken reply for message %s: %s", message.id, speech["message"])
                return {"status": "skipped", "reason": reason}
            raise RuntimeError(speech["message"])

        from .kazi_messages import kazi_sounds, spoken_fields
        from .kazi_voice import save_sound

        room_id = message.chatroom_set.first().id
        message.audio_url = save_sound(room_id, b64decode(speech["data"]["audio_base64"]), "mp3")
        message.has_ai_voice = True
        try:
            message.save(update_fields=["audio_url", "has_ai_voice"])
        except Exception:
            kazi_sounds.delete(message.audio_url)  # the next try makes a new one
            raise

        # Notify room via WebSocket
        from channels.layers import get_channel_layer
        channel_layer = get_channel_layer()
        async_to_sync(channel_layer.group_send)(
            f"chat_{room_id}",
            {
                "type": "ai_voice_ready",
                "message_id": message.id,
                "audio_url": spoken_fields(message)["spoken_url"],
            }
        )

        return message.audio_url
    except Exception as e:
        logger.error("TTS error class=%s", type(e).__name__)
        raise self.retry(exc=e)


@shared_task(ignore_result=True)
def moderate_text_realtime(text_content):
    """
    Real-time text moderation using HF (optional, for suspicious content)
    This runs async and logs results, doesn't block message sending
    """
    InferenceClient = _get_hf_client_cls()
    if not InferenceClient:
        return {"error": "HF not available"}

    try:
        hf_token = os.environ.get('HF_API_TOKEN', '')
        client = InferenceClient(token=hf_token if hf_token else None)

        # Use lightweight toxicity model
        result = client.text_classification(
            text=text_content,
            model="unitary/toxic-bert"
        )

        # Log if toxic (for admin review)
        if result and result[0]['label'] == 'toxic' and result[0]['score'] > 0.7:
            logger.warning(
                "Toxic content detected: score=%s chars=%d",
                result[0]['score'], len(text_content or ""),
            )
            return {"toxic": True, "score": result[0]['score']}

        return {"toxic": False}

    except Exception as e:
        logger.error(f"Realtime moderation error: {e}")
        return {"error": "An unexpected error occurred during moderation."}


@shared_task(ignore_result=True)
def cleanup_old_moderation_batches():
    """
    Cleanup processed batches older than 30 days
    """
    cutoff = timezone.now() - timezone.timedelta(days=30)
    deleted = ModerationBatch.objects.filter(
        status='processed',
        processed_at__lt=cutoff
    ).delete()

    logger.info(f"Cleaned up {deleted[0]} old moderation batches")
    return {"deleted": deleted[0]}


DEFAULT_REMINDER_MISSED_WINDOW_HOURS = 4.0
# A reminder is set at most a year ahead. Far larger windows overflow the date arithmetic.
MAX_REMINDER_MISSED_WINDOW_HOURS = 365 * 24.0


def _reminder_missed_window() -> timedelta:
    raw = getattr(
        settings,
        'REMINDER_MISSED_WINDOW_HOURS',
        DEFAULT_REMINDER_MISSED_WINDOW_HOURS,
    )
    try:
        hours = float(raw)
    except (TypeError, ValueError):
        hours = None
    if (
        hours is None or not math.isfinite(hours)
        or hours <= 0 or hours > MAX_REMINDER_MISSED_WINDOW_HOURS
    ):
        logger.warning(
            "Invalid REMINDER_MISSED_WINDOW_HOURS=%r; using default %s hours",
            raw,
            DEFAULT_REMINDER_MISSED_WINDOW_HOURS,
        )
        hours = DEFAULT_REMINDER_MISSED_WINDOW_HOURS
    return timedelta(hours=hours)


def _is_reminder_stale(scheduled_time, now=None) -> bool:
    if timezone.is_naive(scheduled_time):
        scheduled_time = timezone.make_aware(scheduled_time)
    if now is None:
        now = timezone.now()
    return scheduled_time < now - _reminder_missed_window()


def _mark_reminder_missed(
    reminder_id: int, *, claim_held: bool = False, now=None
) -> bool:
    """Move a stale pending reminder to missed under the delivery claim.

    The update repeats the stale-time condition so a reminder rescheduled
    after the caller's read stays pending until its new time.
    """
    if not claim_held and not _claim_reminder_delivery(reminder_id):
        return False
    try:
        if now is None:
            now = timezone.now()
        cutoff = now - _reminder_missed_window()
        return bool(
            Reminder.objects.filter(
                pk=reminder_id,
                status='pending',
                scheduled_time__lt=cutoff,
            ).update(status='missed')
        )
    finally:
        _release_reminder_claim(reminder_id)


@shared_task(ignore_result=True)
def check_due_reminders():
    """Dispatch pending reminders scheduled at or before the current time.

    Pending reminders older than ``REMINDER_MISSED_WINDOW_HOURS`` become
    ``missed`` without delivery. Return a dict whose ``processed`` count
    includes dispatches that did not raise, not confirmed deliveries;
    ``missed`` counts rows moved to missed by this sweep. Individual errors
    are skipped; database query errors propagate.
    """
    now = timezone.now()
    due_reminders = Reminder.objects.filter(
        status='pending',
        scheduled_time__lte=now
    ).select_related('user')

    count = 0
    missed_count = 0
    for reminder in due_reminders:
        try:
            if _is_reminder_stale(reminder.scheduled_time, now):
                if _mark_reminder_missed(reminder.id, now=now):
                    missed_count += 1
                continue
            _dispatch_due_reminder(reminder.id)
            count += 1
        except Exception as e:
            logger.error(f"Error queueing reminder {reminder.id}: {e}")

    return {"processed": count, "missed": missed_count}


def _dispatch_due_reminder(reminder_id: int):
    """Run delivery locally when IN_PROCESS_SCHEDULER is on; otherwise queue it.

    Return the Celery result. Local task errors are stored in the eager result;
    errors publishing to the broker propagate.
    """
    if getattr(settings, "IN_PROCESS_SCHEDULER", False):
        return send_reminder.apply(args=(reminder_id,), throw=False)
    return send_reminder.delay(reminder_id)


def schedule_reminder_delivery(reminder_id: int, scheduled_time):
    if not scheduled_time:
        return
    if timezone.is_naive(scheduled_time):
        scheduled_time = timezone.make_aware(scheduled_time)
    send_reminder.apply_async((reminder_id,), eta=scheduled_time)


REMINDER_URGENT_MAX_RETRIES = 5
REMINDER_RETRY_BASE_SECONDS = 30
REMINDER_RETRY_CAP_SECONDS = 300


def _is_user_online(user) -> bool:
    """A user is online while the presence service has a fresh beat for them."""
    from chatbot.presence import is_user_online

    user_id = getattr(user, "id", None)
    if not user_id:
        return False
    return is_user_online(user_id)


def _resolve_delivery_mode(reminder: Reminder) -> str:
    """Decode the channel flags into the delivery mode set at creation.

    auto        -> both flags set  (chat plus Telegram when away at fire time)
    email       -> via_email only
    whatsapp    -> via_whatsapp only
    in_app      -> neither flag
    """
    if reminder.via_email and reminder.via_whatsapp:
        return "auto"
    if reminder.via_email:
        return "email"
    if reminder.via_whatsapp:
        return "whatsapp"
    return "in_app"


def _reminder_retry_delay(retries: int) -> int:
    return min(REMINDER_RETRY_BASE_SECONDS * (2 ** max(retries, 0)), REMINDER_RETRY_CAP_SECONDS)


def _send_reminder_email(reminder: Reminder) -> bool:
    from chatbot.reminder_channels import email_provider
    from orchestration.connectors.gmail_connector import GmailConnector
    from orchestration.connectors.mailgun_connector import MailgunConnector

    if email_provider(reminder.user) == "gmail":
        connector = GmailConnector()
    else:
        connector = MailgunConnector()
    try:
        resp = async_to_sync(connector.execute)({
            "action": "send_email",
            "to": getattr(reminder.user, 'email', None),
            "subject": f"Reminder: {reminder.content[:60]}",
            "text": reminder.content,
        }, {"user_id": reminder.user_id})
    except Exception as exc:
        logger.warning("Reminder email attempt failed: %s", exc)
        return False
    if not isinstance(resp, dict):
        return False
    if resp.get("mock"):
        return False
    return resp.get("status") in ("sent", "success")


def _send_reminder_telegram(reminder: Reminder) -> bool:
    if not (
        getattr(settings, "TELEGRAM_BOT_TOKEN", None)
        or os.environ.get("TELEGRAM_BOT_TOKEN")
    ):
        return False
    try:
        from users.models import UserIntegration

        integration = UserIntegration.objects.filter(
            user_id=reminder.user_id,
            integration_type="telegram",
            is_connected=True,
        ).first()
        chat_id = (integration.metadata or {}).get("chat_id") if integration else None
        if not chat_id:
            return False
        from orchestration.connectors.telegram_bot_connector import TelegramBotConnector

        resp = async_to_sync(TelegramBotConnector().execute)({
            "action": "send_telegram_message",
            "chat_id": chat_id,
            "message": f"Reminder: {reminder.content}",
        }, {"user_id": reminder.user_id})
        return bool(isinstance(resp, dict) and resp.get("status") == "success")
    except Exception as exc:
        logger.warning("Reminder telegram attempt failed: %s", exc)
        return False


def _reminder_room(reminder: Reminder) -> Optional[Chatroom]:
    """The room a reminder belongs in, while the person who set it is there."""
    return reminder.room if reminder.room_id and is_here(reminder.room_id, reminder.user_id) else None


def _post_while_here(room: Chatroom, user_id: int, content: str, origin: str) -> bool:
    """Post in the room for a person who is in it. False, and nothing posted, once they are out.

    A removal waits until the message is saved, so the room never gets it after they went.
    """
    with transaction.atomic():
        hold_rooms([room.pk])
        if not is_here(room.pk, user_id, hold=True):
            return False
        message = persist_kazi_message(room, content=content, origin=origin, broadcast=False)
    broadcast_kazi_message(room, message, content)
    return True


def _deliver_reminder_to_chat(reminder: Reminder) -> Optional[bool]:
    """Whether it was posted, or None when its owner is not in the room."""
    room = reminder.room
    if not room:
        return None
    try:
        # The persisted Message is the delivery: the realtime push is best
        # effort, so a push failure cannot make the row retry and post a
        # duplicate into the room.
        return _post_while_here(room, reminder.user_id, f"Reminder: {reminder.content}", ORIGIN_REMINDER) or None
    except KaziMessageError:
        return False
    except Exception as exc:
        logger.warning("Reminder chat delivery failed: %s", exc)
        return False


def _send_reminder_whatsapp(reminder: Reminder) -> bool:
    """Send a reminder over WhatsApp; a mock reply is never a delivery."""
    try:
        from orchestration.connectors.whatsapp_connector import WhatsAppConnector
        from chatbot.reminder_channels import user_phone

        to = user_phone(reminder.user)
        if not to:
            return False
        resp = WhatsAppConnector()._send_message_sync(
            to, f"Reminder: {reminder.content}"
        )
        if not isinstance(resp, dict):
            return False
        if resp.get("mock"):
            return False
        return resp.get("status") == "sent"
    except Exception as exc:
        logger.warning("Reminder whatsapp attempt failed: %s", exc)
        return False


def _deliver_reminder(reminder: Reminder, create_notification: bool = True) -> Tuple[bool, str]:
    """Deliver a reminder's base channel. Returns (delivered, channel).

    A reminder created in a room is delivered in that room while its owner is
    in it; presence does not gate it. Without a room, or once the owner is out
    of it, the in-app notification is the base.
    Extra channels are delivered separately so a failure there cannot take a
    chat delivery down with it.
    """
    posted = _deliver_reminder_to_chat(reminder) if reminder.room_id else None
    if posted is not None:
        if create_notification:
            _notify_reminder(reminder, reminder.room)
        return posted, "chat"
    if reminder.room_id and _keep_earlier_notification(reminder):
        return True, "in_app"
    told = (create_notification or bool(reminder.room_id)) and _notify_reminder(reminder, None)
    return told, "in_app"


def _notify_reminder(reminder: Reminder, room: Optional[Chatroom]) -> bool:
    try:
        from notifications.services import NotificationService
        NotificationService.notify(
            user=reminder.user,
            event_type="reminder.due",
            title="Reminder",
            body=reminder.content,
            severity="warning" if reminder.priority == "high" else "info",
            related_reminder=reminder,
            related_room=room,
            channels={"in_app": True, "email": False, "whatsapp": False},
        )
        return True
    except Exception:
        logger.exception("Reminder in-app notification failed")
        return False


def _keep_earlier_notification(reminder: Reminder) -> bool:
    """An attempt before its owner went may have notified them: keep that one, without the room."""
    from notifications.models import Notification

    try:
        return bool(Notification.objects.filter(
            user_id=reminder.user_id, event_type="reminder.due", related_reminder=reminder,
            created_at__gte=reminder.scheduled_time,
        ).update(related_room=None))
    except Exception:
        logger.exception("Earlier reminder notification not read")
        return False


def _extra_channels_for_reminder(reminder: Reminder) -> list:
    """Resolve the extra channels implied by the stored delivery mode.

    ``auto`` never adds email: it adds Telegram only when the user is away.
    Readiness is checked again by the delivering task at fire time.
    """
    mode = _resolve_delivery_mode(reminder)
    if mode == "email":
        return ["email"]
    if mode == "whatsapp":
        return ["whatsapp"]
    if mode == "auto":
        return [] if _is_user_online(reminder.user) else ["telegram"]
    return []


def _send_extra_channel(reminder: Reminder, channel: str) -> bool:
    if channel == "email":
        return _send_reminder_email(reminder)
    if channel == "whatsapp":
        return _send_reminder_whatsapp(reminder)
    if channel == "telegram":
        return _send_reminder_telegram(reminder)
    return False


def _channel_now(reminder: Reminder) -> str:
    """For a job queued before attempts carried their channel."""
    return "chat" if _reminder_room(reminder) else "in_app"


def _delivery_base_label(channel: str) -> str:
    return "in chat" if channel == "chat" else "in-app"


def _append_reminder_error(reminder: Reminder, message: str) -> None:
    current = (reminder.error_log or "").strip()
    combined = f"{current}; {message}" if current else message
    Reminder.objects.filter(pk=reminder.pk).update(error_log=combined)
    reminder.error_log = combined


def _dispatch_extra_channels(reminder: Reminder, delivered_on: str):
    """Queue extra channels after the base delivery has been recorded.

    The task re-checks readiness at fire time; this only decides whether
    there is anything to queue.

    In the lite/eager profiles the task is run inline with retries disabled:
    an inline ``self.retry`` would execute every backoff attempt inside the
    scheduler tick, so one attempt is made there and its failure is written
    to ``error_log`` like any other final failure.
    """
    channels = _extra_channels_for_reminder(reminder)
    if not channels:
        return None
    if (
        getattr(settings, "IN_PROCESS_SCHEDULER", False)
        or getattr(settings, "CELERY_TASK_ALWAYS_EAGER", False)
    ):
        return deliver_reminder_extra_channels.apply(
            args=(reminder.id, channels, False), kwargs={"delivered_on": delivered_on}
        )
    return deliver_reminder_extra_channels.delay(reminder.id, channels, delivered_on=delivered_on)


@shared_task(bind=True, max_retries=REMINDER_URGENT_MAX_RETRIES, ignore_result=True)
def deliver_reminder_extra_channels(
    self, reminder_id: int, channels=None, allow_retries=True, delivered_on=None
):
    """Deliver email/WhatsApp/Telegram after the room already has the reminder.

    Non-urgent reminders get one attempt per channel. Urgent ones retry with
    the existing backoff when ``allow_retries`` is true (the queued worker
    profile). The eager/lite caller passes false so the scheduler tick is not
    held for the whole backoff. The final failure is appended to ``error_log``
    while the row stays ``sent`` because the base delivery succeeded.
    """
    reminder = Reminder.objects.filter(id=reminder_id).select_related(
        "user", "room"
    ).first()
    if not reminder:
        return {"status": "skipped", "reason": "not_found"}
    if reminder.status != "sent":
        return {"status": "skipped", "reason": "not_sent"}

    if channels is None:
        channels = _extra_channels_for_reminder(reminder)
    if not channels:
        return {"status": "skipped", "reason": "no_extra_channels"}

    from chatbot.reminder_channels import channel_ready

    mode = _resolve_delivery_mode(reminder)
    failed = []
    reasons = {}
    for channel in channels:
        ready, reason = channel_ready(reminder.user, channel)
        if not ready:
            # Auto only offers Telegram opportunistically; if it is not set
            # up at fire time there is nothing to report.
            if mode == "auto":
                continue
            failed.append(channel)
            reasons[channel] = f"not sent: {reason}"
            continue
        if not _send_extra_channel(reminder, channel):
            failed.append(channel)
            reasons[channel] = "failed"

    if not failed:
        return {"status": "sent", "channels": channels}

    attempts = self.request.retries + 1
    if (
        allow_retries
        and reminder.priority == "high"
        and self.request.retries < self.max_retries
    ):
        raise self.retry(
            exc=RuntimeError(
                f"reminder {reminder.id} extra channel delivery failed"
            ),
            countdown=_reminder_retry_delay(self.request.retries),
            args=(reminder_id, failed),
        )

    details = []
    for channel in failed:
        if reasons[channel] == "failed":
            details.append(
                f"{channel} failed after {attempts} attempt(s): not sent"
            )
        else:
            details.append(f"{channel} {reasons[channel]}")
    details.append(f"delivered {_delivery_base_label(delivered_on or _channel_now(reminder))}")
    _append_reminder_error(reminder, "; ".join(details))
    return {"status": "failed", "channels": failed, "attempts": attempts}


REMINDER_CLAIM_TTL_SECONDS = 7200


def _should_create_notification(reminder: Reminder, retries: int) -> bool:
    """In-app mode retries must recreate the notification: it is the
    delivery itself, so a retry implies the previous attempt failed.
    External modes only notify on the first attempt to avoid stacking
    duplicate in-app rows across retries."""
    return retries == 0 or _resolve_delivery_mode(reminder) == "in_app"


def _claim_reminder_delivery(reminder_id: int) -> bool:
    """Atomically claim delivery for a reminder row.

    The periodic scanner and the ETA task can both queue the same row,
    and both would read status='pending'. ``cache.add`` is a single atomic
    add on both Redis (SET NX) and LocMem, so the claim works in the lite and
    full profiles without a schema change. Fail closed: if the claim store
    errors (or the production Redis cache swallows the outage) the delivery is
    skipped rather than risking a duplicate.
    """
    try:
        return bool(cache.add(
            f"reminder_claim:{reminder_id}", "1", timeout=REMINDER_CLAIM_TTL_SECONDS
        ))
    except Exception:
        logger.warning(
            "Reminder claim store failed for %s; skipping delivery",
            reminder_id,
            exc_info=True,
        )
        return False


def _release_reminder_claim(reminder_id: int) -> None:
    """Delete the reminder's delivery claim, suppressing cache errors."""
    try:
        cache.delete(f"reminder_claim:{reminder_id}")
    except Exception:
        logger.warning(
            "Reminder claim release failed for %s", reminder_id, exc_info=True
        )


def _finalize_failed_delivery(reminder: Reminder, attempts: int, channel: str) -> None:
    """Dead-letter a reminder whose delivery exhausted its retries."""
    Reminder.objects.filter(pk=reminder.pk).update(
        status='failed',
        error_log=f"dead letter after {attempts} delivery attempt(s) on {channel}",
    )
    reminder.status = 'failed'
    try:
        from notifications.services import NotificationService
        NotificationService.notify(
            user=reminder.user,
            event_type="system.warning",
            title="Reminder delivery failed",
            body=f"Could not deliver: {reminder.content}",
            email_body="Open Kazi to see which reminder it was.",
            severity="warning",
            related_reminder=reminder,
            related_room=_reminder_room(reminder),
        )
    except Exception:
        logger.exception("Reminder failure notification failed")


def _handle_stale_reminder(
    reminder: Reminder, retries: int, *, now, claim_held: bool = False, failed_on: Optional[str] = None
) -> Dict[str, Any]:
    """Apply the missed policy to a stale reminder at the task's seam.

    An urgent retry that crossed the cutoff may already have delivered its
    in-app notification, so it ends on the failed-delivery path instead of
    being reported as missed.
    """
    if retries > 0:
        channel = failed_on or _channel_now(reminder)
        _finalize_failed_delivery(reminder, retries + 1, channel)
        _release_reminder_claim(reminder.id)
        return {"status": "dead_letter", "channel": channel}
    if not _mark_reminder_missed(reminder.id, claim_held=claim_held, now=now):
        reason = "state_changed" if claim_held else "delivery_in_progress"
        return {"status": "skipped", "reason": reason}
    return {"status": "missed"}


@shared_task(bind=True, max_retries=REMINDER_URGENT_MAX_RETRIES, ignore_result=True)
def send_reminder(self, reminder_id: int, failed_on: Optional[str] = None):
    """``failed_on`` is the channel of the attempt before a retry: the owner may have left or come back since."""
    reminder = Reminder.objects.filter(id=reminder_id).select_related('user').first()
    if not reminder:
        return {"status": "skipped", "reason": "not_found"}
    if reminder.status != 'pending':
        return {"status": "skipped", "reason": "not_pending"}

    now = timezone.now()
    scheduled_time = reminder.scheduled_time
    if timezone.is_naive(scheduled_time):
        scheduled_time = timezone.make_aware(scheduled_time)

    if scheduled_time > now:
        # The dedupe path can push a pending reminder later by up to a
        # minute; the earlier-queued task must not deliver before the
        # updated time, so any future time reschedules.
        schedule_reminder_delivery(reminder_id, scheduled_time)
        return {"status": "rescheduled", "run_at": scheduled_time.isoformat()}

    if _is_reminder_stale(scheduled_time, now):
        return _handle_stale_reminder(
            reminder, self.request.retries, now=now, failed_on=failed_on
        )

    if self.request.retries == 0 and not _claim_reminder_delivery(reminder_id):
        return {"status": "skipped", "reason": "delivery_in_progress"}

    # Reload after taking the claim: the sweep may have marked the row missed
    # or a new request may have moved its time while this task held an older
    # read.
    try:
        fresh = Reminder.objects.filter(id=reminder_id).select_related('user').first()
    except Exception:
        # A claim left behind would block the row for two hours, long enough
        # for a short window to turn it into a miss.
        _release_reminder_claim(reminder_id)
        raise
    if not fresh:
        _release_reminder_claim(reminder_id)
        return {"status": "skipped", "reason": "not_found"}
    if fresh.status != 'pending':
        _release_reminder_claim(reminder_id)
        return {"status": "skipped", "reason": "not_pending"}

    now = timezone.now()
    fresh_scheduled = fresh.scheduled_time
    if timezone.is_naive(fresh_scheduled):
        fresh_scheduled = timezone.make_aware(fresh_scheduled)
    if fresh_scheduled > now:
        _release_reminder_claim(reminder_id)
        schedule_reminder_delivery(reminder_id, fresh_scheduled)
        return {"status": "rescheduled", "run_at": fresh_scheduled.isoformat()}
    if _is_reminder_stale(fresh_scheduled, now):
        return _handle_stale_reminder(
            fresh, self.request.retries, now=now, claim_held=True, failed_on=failed_on
        )

    reminder = fresh
    delivered, channel = _deliver_reminder(
        reminder, create_notification=_should_create_notification(reminder, self.request.retries)
    )
    if delivered:
        # Queryset update on purpose: Reminder.save() runs full_clean(),
        # which rejects any save after scheduled_time is in the past, and
        # that crash left delivered reminders stuck in 'pending' forever.
        Reminder.objects.filter(pk=reminder.pk).update(
            status='sent',
            sent_at=now,
            error_log='',
        )
        try:
            _dispatch_extra_channels(reminder, channel)
        except Exception as exc:
            logger.warning(
                "Reminder extra channel dispatch failed for %s",
                reminder_id,
                exc_info=True,
            )
            try:
                channels = _extra_channels_for_reminder(reminder)
            except Exception:
                channels = []
            label = ", ".join(channels) if channels else "extra channels"
            _append_reminder_error(
                reminder,
                # error_log reaches the user and the model (list_reminders);
                # a broker error can name hosts, so only the class is kept.
                f"{label} not queued: {type(exc).__name__}; "
                f"delivered {_delivery_base_label(channel)}",
            )
        _release_reminder_claim(reminder_id)
        return {"status": "sent", "channel": channel}

    # Urgent reminders get retries with exponential backoff before the
    # dead-letter: the user must be able to rely on the email arriving.
    # The claim is held across retries so the periodic scanner cannot
    # queue a competing delivery for the same row.
    if reminder.priority == 'high' and self.request.retries < self.max_retries:
        attempt = self.request.retries + 1
        Reminder.objects.filter(pk=reminder.pk).update(
            error_log=f"delivery attempt {attempt} failed on {channel}",
        )
        countdown = _reminder_retry_delay(self.request.retries)
        raise self.retry(
            exc=RuntimeError(f"reminder {reminder.id} delivery failed on {channel}"),
            countdown=countdown,
            kwargs={"failed_on": channel},
        )

    _finalize_failed_delivery(reminder, self.request.retries + 1, channel)
    _release_reminder_claim(reminder_id)
    return {"status": "dead_letter", "channel": channel}


@shared_task(bind=True, max_retries=2, default_retry_delay=30, ignore_result=True)
def process_document_task(self, document_id):
    """
    Extract text and metadata from uploaded documents
    """
    try:
        doc = DocumentUpload.objects.get(id=document_id)
        doc.status = 'processing'
        doc.save()

        logger.info(f"Processing document {document_id} ({doc.file_type})")

        file_path = doc.file_path
        # If using local storage, file_path needs to be joined with MEDIA_ROOT
        full_path = os.path.join(settings.MEDIA_ROOT, file_path)

        if not os.path.exists(full_path):
            doc.status = 'failed'
            doc.processed_text = "File not found on storage"
            doc.save()
            return {"error": "file_not_found"}

        extracted_text = ""
        metadata = {}

        if doc.file_type == 'pdf':
            extracted_text, metadata = extract_text_from_pdf(full_path)
        elif doc.file_type == 'image':
            extracted_text, metadata = extract_text_from_image(full_path)

        doc.processed_text = extracted_text
        doc.extracted_metadata = metadata
        doc.status = 'completed'
        doc.save()

        logger.info(f"Successfully processed document {document_id}")
        return {"status": "success", "length": len(extracted_text)}

    except DocumentUpload.DoesNotExist:
        logger.error(f"Document {document_id} not found")
        return {"error": "doc_not_found"}
    except Exception as e:
        logger.error(f"Error processing document {document_id}: {e}")
        logger.error(traceback.format_exc())

        # Update status to failed
        try:
            doc = DocumentUpload.objects.get(id=document_id)
            doc.status = 'failed'
            doc.save()
        except Exception:
            pass

        raise self.retry(exc=e)


def extract_text_from_pdf(file_path):
    """Utility to extract text from a PDF file"""
    text = ""
    metadata = {}
    try:
        try:
            import pypdf
        except ImportError:
            logger.error("pypdf not installed. PDF extraction disabled.")
            return "PDF extraction unavailable (missing dependency).", {}
        with open(file_path, 'rb') as f:
            reader = pypdf.PdfReader(f)
            metadata = {
                "pages": len(reader.pages),
                "info": reader.metadata if reader.metadata else {}
            }

            # Extract from first 10 pages to avoid prompt bloat
            for i in range(min(len(reader.pages), 10)):
                text += reader.pages[i].extract_text() + "\n"

        return text.strip(), metadata
    except Exception as e:
        logger.error(f"PDF extraction error: {e}")
        return f"Extraction failed: {str(e)}", {}


def extract_text_from_image(file_path):
    """Utility to extract metadata and basic info from an image"""
    metadata = {}
    try:
        try:
            from PIL import Image
        except ImportError:
            logger.error("Pillow not installed. Image extraction disabled.")
            return "Image extraction unavailable (missing dependency).", {}
        with Image.open(file_path) as img:
            metadata = {
                "format": img.format,
                "size": img.size,
                "mode": img.mode
            }
        return "Indexed image metadata.", metadata
    except Exception as e:
        logger.error(f"Image extraction error: {e}")
        return f"Image extraction failed: {str(e)}", {}


def _normalize_base64(value):
    if not isinstance(value, str):
        return None
    value = value.strip().replace(" ", "+")
    padding = 4 - (len(value) % 4)
    if padding < 4:
        value += "=" * padding
    return value


def _get_room_cipher(chatroom):
    return room_cipher(chatroom)


def _decrypt_message_content(message, cipher):
    raw_content = message.content
    try:
        parsed_payload = json.loads(raw_content)
    except (json.JSONDecodeError, TypeError):
        return raw_content if isinstance(raw_content, str) else ""

    if not isinstance(parsed_payload, dict) or "data" not in parsed_payload or "nonce" not in parsed_payload:
        return raw_content if isinstance(raw_content, str) else ""

    if cipher is None:
        return ""

    data = _normalize_base64(parsed_payload.get("data"))
    nonce = _normalize_base64(parsed_payload.get("nonce"))
    if not data or not nonce:
        return ""

    try:
        decrypted = cipher.decrypt(b64decode(nonce), b64decode(data), None)
        payload = json.loads(decrypted.decode("utf-8"))
        if isinstance(payload, dict):
            return payload.get("content", "")
        return ""
    except InvalidKey:
        logger.warning("Context summary: invalid decryption key.")
        return ""
    except Exception as exc:
        logger.warning(f"Context summary: decrypt failed ({exc})")
        return ""


def _coerce_list(value):
    if isinstance(value, list):
        return value
    if isinstance(value, str):
        return [item.strip() for item in value.split(",") if item.strip()]
    return []


def _coerce_memory_list(value):
    if isinstance(value, list):
        return value
    return []


def _memory_sort_key(entry):
    if not isinstance(entry, dict):
        return ""
    return str(entry.get("updated_at") or entry.get("date") or "")


def _merge_memory_by_key(existing, incoming, key_field, max_items=25):
    merged = {}
    for item in _coerce_memory_list(existing):
        if not isinstance(item, dict):
            continue
        key = str(item.get(key_field) or "").strip().lower()
        if not key:
            continue
        merged[key] = dict(item)
    for item in _coerce_memory_list(incoming):
        if not isinstance(item, dict):
            continue
        key = str(item.get(key_field) or "").strip().lower()
        if not key:
            continue
        merged[key] = dict(item)
    merged_list = list(merged.values())
    merged_list.sort(key=_memory_sort_key, reverse=True)
    return merged_list[:max_items]


_DEDUP_STOPWORDS = {
    'the', 'a', 'an', 'and', 'or', 'is', 'are', 'am', 'was', 'were',
    'be', 'been', 'being', 'have', 'has', 'had', 'do', 'does', 'did',
    'will', 'would', 'could', 'should', 'may', 'might', 'must', 'can',
    'in', 'on', 'at', 'to', 'for', 'of', 'with', 'by', 'from', 'as',
    'it', 'this', 'that', 'these', 'those', 'i', 'you', 'he', 'she',
    'we', 'they', 'my', 'your', 'his', 'her', 'its', 'our', 'their',
}


def _tokenize_for_dedup(text):
    """Extract meaningful word set for similarity comparison."""
    return {
        w.lower() for w in re.findall(r'\b\w+\b', text)
        if w.lower() not in _DEDUP_STOPWORDS and len(w) > 1
    }


def _is_duplicate_note(content, note_type, recent_notes):
    """Return True if content is too similar to an existing recent note of the same type.

    Uses Jaccard similarity with a 0.6 threshold — catches rephrasings like
    'Flight to Nairobi booked' vs 'Booked flight to Nairobi'.
    """
    incoming_words = _tokenize_for_dedup(content)
    if not incoming_words:
        return False

    for existing_content, existing_type in recent_notes:
        if existing_type != note_type:
            continue
        existing_words = _tokenize_for_dedup(existing_content)
        if not existing_words:
            continue
        overlap = len(incoming_words & existing_words)
        union = len(incoming_words | existing_words)
        if union > 0 and (overlap / union) >= 0.6:
            return True
    return False


@shared_task(bind=True, max_retries=2, default_retry_delay=60, ignore_result=True)
def refresh_room_context_summary(self, room_id, message_id=None, message_delta=1):
    """
    Update RoomContext summary/topics/notes with lightweight throttling.
    """
    try:
        room = Chatroom.objects.get(id=room_id)
        context, _ = RoomContext.objects.get_or_create(chatroom=room)
        now = timezone.now()

        min_messages = getattr(settings, "CONTEXT_SUMMARY_MIN_MESSAGES", 6)
        min_minutes = getattr(settings, "CONTEXT_SUMMARY_MIN_MINUTES", 10)
        max_minutes = getattr(settings, "CONTEXT_SUMMARY_MAX_MINUTES", 120)
        max_messages = getattr(settings, "CONTEXT_SUMMARY_MAX_MESSAGES", 40)

        try:
            delta = int(message_delta)
        except (TypeError, ValueError):
            delta = 1
        if delta < 1:
            delta = 1
        context.message_count = (context.message_count or 0) + delta
        minutes_since = None
        if context.last_compressed_at:
            minutes_since = (now - context.last_compressed_at).total_seconds() / 60.0

        should_summarize = False
        if context.message_count >= min_messages and (minutes_since is None or minutes_since >= min_minutes):
            should_summarize = True
        elif minutes_since is not None and minutes_since >= max_minutes:
            should_summarize = True

        if not should_summarize:
            context.save(update_fields=["message_count", "updated_at"])
            return {"status": "skipped", "reason": "throttled"}

        messages = list(
            room.chats.select_related("member__User").order_by("-timestamp")[:max_messages]
        )
        messages.reverse()

        cipher = _get_room_cipher(room)
        lines = []
        for msg in messages:
            content = _decrypt_message_content(msg, cipher)
            if not content:
                continue
            member_name = "Unknown"
            if msg.member and getattr(msg.member, "User", None):
                member_name = msg.member.User.username
            content = content.strip()
            if not content:
                continue
            if len(content) > 600:
                content = content[:600] + "..."
            lines.append(f"{member_name}: {content}")

        if not lines:
            context.save(update_fields=["message_count", "updated_at"])
            return {"status": "skipped", "reason": "no_content"}

        system_prompt = "\n".join([
            "You summarize chatroom context for an AI assistant.",
            "Return JSON only with keys:",
            "summary: 2-4 sentence summary.",
            "active_topics: list of up to 5 short topics.",
            "notes: list of objects {type, content, priority}.",
            "highlights: list of up to 5 short strings.",
            "memory_facts: list of objects {key, value, confidence}. Keep only durable facts.",
            "memory_preferences: list of objects {key, value, confidence}.",
            "memory_episodes: list of objects {summary, date, importance}.",
            "Valid note types: decision, action_item, insight, reminder, reference.",
            "Valid priorities: low, medium, high.",
            "Valid importance: low, medium, high.",
            "Only include memory items that are stable and helpful later.",
        ])

        user_prompt = "\n".join([
            f"Existing summary: {context.summary or ''}",
            f"Existing facts: {[fact for fact in context.memory_facts or [] if not is_private_fact(fact)][:10]}",
            f"Existing preferences: {(context.memory_preferences or [])[:10]}",
            f"Existing episodes: {(context.memory_episodes or [])[:6]}",
            "",
            "Conversation (most recent last):",
            "\n".join(lines),
            "",
            "Return JSON only.",
        ])

        llm = get_llm_client()
        response_text = async_to_sync(llm.generate_text)(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            temperature=0.2,
            max_tokens=700,
            json_mode=True,
        )
        payload = extract_json(response_text) or {}

        summary_text = str(payload.get("summary") or "").strip()
        active_topics = _coerce_list(payload.get("active_topics"))[:5]
        notes = payload.get("notes") if isinstance(payload.get("notes"), list) else []
        highlights = _coerce_list(payload.get("highlights"))[:5]
        memory_facts = [fact for fact in _coerce_memory_list(payload.get("memory_facts")) if not is_private_fact(fact)]
        memory_preferences = _coerce_memory_list(payload.get("memory_preferences"))
        memory_episodes = _coerce_memory_list(payload.get("memory_episodes"))

        if summary_text:
            context.summary = summary_text
        if active_topics:
            context.active_topics = active_topics

        if memory_facts:
            for item in memory_facts:
                if isinstance(item, dict) and "updated_at" not in item:
                    item["updated_at"] = now.isoformat()
            context.memory_facts = _merge_memory_by_key(
                context.memory_facts,
                memory_facts,
                "key",
                max_items=30,
            )
        if memory_preferences:
            for item in memory_preferences:
                if isinstance(item, dict) and "updated_at" not in item:
                    item["updated_at"] = now.isoformat()
            context.memory_preferences = _merge_memory_by_key(
                context.memory_preferences,
                memory_preferences,
                "key",
                max_items=20,
            )
        if memory_episodes:
            for item in memory_episodes:
                if isinstance(item, dict) and "updated_at" not in item:
                    item["updated_at"] = now.isoformat()
            context.memory_episodes = _merge_memory_by_key(
                context.memory_episodes,
                memory_episodes,
                "summary",
                max_items=20,
            )
        if memory_facts or memory_preferences or memory_episodes:
            context.memory_updated_at = now

        context.last_compressed_at = now
        context.message_count = 0
        context.save(update_fields=[
            "summary",
            "active_topics",
            "memory_facts",
            "memory_preferences",
            "memory_episodes",
            "memory_updated_at",
            "last_compressed_at",
            "message_count",
            "updated_at",
        ])

        created_notes = 0
        allowed_types = {"decision", "action_item", "insight", "reminder", "reference"}
        allowed_priorities = {"low", "medium", "high"}

        # Pre-fetch recent notes for similarity-based dedup
        recent_notes_for_dedup = list(
            RoomNote.objects.filter(
                room_context=context,
                created_at__gte=now - timedelta(days=7),
            ).values_list("content", "note_type")
        )

        for note in notes[:8]:
            if not isinstance(note, dict):
                continue
            note_type = str(note.get("type") or "insight").strip()
            if note_type not in allowed_types:
                note_type = "insight"
            content = str(note.get("content") or "").strip()
            if not content:
                continue
            priority = str(note.get("priority") or "medium").strip()
            if priority not in allowed_priorities:
                priority = "medium"
            # Similarity-based dedup: skip if a recent note of the same type
            # has high word-overlap (Jaccard > 0.6) with the incoming content
            if _is_duplicate_note(content, note_type, recent_notes_for_dedup):
                continue
            RoomNote.objects.create(
                room_context=context,
                note_type=note_type,
                content=content,
                created_by=None,
                is_ai_generated=True,
                priority=priority,
                tags=note.get("tags") if isinstance(note.get("tags"), list) else [],
            )
            # Track within-batch dedup so later notes in this loop don't duplicate this one
            recent_notes_for_dedup.append((content, note_type))
            created_notes += 1

        daily_summary, created = DailySummary.objects.get_or_create(
            room_context=context,
            date=now.date(),
            defaults={
                "summary": summary_text or context.summary or "",
                "highlights": highlights,
                "message_count": len(messages),
                "participant_count": room.participants.count(),
                "notes_created": created_notes,
            },
        )
        if not created:
            if summary_text:
                daily_summary.summary = summary_text
            if highlights:
                daily_summary.highlights = highlights
            daily_summary.message_count = len(messages)
            daily_summary.participant_count = room.participants.count()
            daily_summary.notes_created = daily_summary.notes_created + created_notes
            daily_summary.save(update_fields=[
                "summary",
                "highlights",
                "message_count",
                "participant_count",
                "notes_created",
            ])

        return {"status": "success", "notes_created": created_notes}

    except Chatroom.DoesNotExist:
        logger.warning(f"Context summary: room {room_id} not found")
        return {"status": "skipped", "reason": "room_not_found"}
    except Exception as exc:
        logger.error(f"Context summary failed: {exc}")
        logger.error(traceback.format_exc())
        return {"status": "error", "reason": str(exc)}


@shared_task(ignore_result=True)
def sweep_memory_notes():
    """
    Periodic sweep of RoomNote lifecycle:
    1. Priority decay for untouched action_items (7d high→medium, 14d medium→low)
    2. Auto-archive low-priority action_items/reminders untouched 30d
    3. Archive completed notes older than 7d
    4. Cap memory_episodes at 50 per room
    Never auto-archive: decisions, insights, references, written notes.
    """
    now = timezone.now()
    day7 = now - timedelta(days=7)
    day14 = now - timedelta(days=14)
    day30 = now - timedelta(days=30)

    # Protected types that should never be auto-archived
    protected_types = {"decision", "insight", "reference", "written"}

    updated_priority = 0
    archived_count = 0
    episodes_trimmed = 0

    try:
        # 1. Priority decay for action_items
        # high → medium after 7d untouched
        decay_high = RoomNote.objects.filter(
            note_type="action_item",
            is_archived=False,
            is_completed=False,
            priority="high",
            updated_at__lt=day7,
        )
        updated_priority += decay_high.update(priority="medium")

        # medium → low after 14d untouched
        decay_medium = RoomNote.objects.filter(
            note_type="action_item",
            is_archived=False,
            is_completed=False,
            priority="medium",
            updated_at__lt=day14,
        )
        updated_priority += decay_medium.update(priority="low")

        # 2. Auto-archive: low-priority action_items/reminders untouched 30d
        stale_notes = list(RoomNote.objects.filter(
            note_type__in=["action_item", "reminder"],
            is_archived=False,
            is_completed=False,
            priority="low",
            updated_at__lt=day30,
        ).select_related("room_context"))

        for note in stale_notes:
            _archive_note_to_episode(note, "auto-archived: stale 30d")
            archived_count += 1

        # 3. Archive completed notes older than 7d
        completed_old = list(RoomNote.objects.filter(
            is_completed=True,
            is_archived=False,
            completed_at__lt=day7,
        ).select_related("room_context"))

        for note in completed_old:
            if note.note_type in protected_types:
                continue
            _archive_note_to_episode(note, "auto-archived: completed >7d")
            archived_count += 1

        # 4. Cap memory_episodes at 50 per room
        from chatbot.models import RoomContext as RC
        for ctx in RC.objects.filter(memory_episodes__len__gt=50) if hasattr(RC.objects, 'filter') else []:
            pass  # JSONField length filtering not standard; handled below

        for ctx in RoomContext.objects.exclude(memory_episodes=[]):
            episodes = ctx.memory_episodes or []
            if len(episodes) > 50:
                ctx.memory_episodes = episodes[-50:]
                ctx.save(update_fields=["memory_episodes"])
                episodes_trimmed += 1

        # 5. Prune stale memory_facts (>90 days old)
        facts_pruned = 0
        cutoff_iso = (now - timedelta(days=90)).isoformat()
        for ctx in RoomContext.objects.exclude(memory_facts=[]).exclude(memory_facts__isnull=True):
            if not ctx.memory_facts:
                continue
            original_len = len(ctx.memory_facts)
            ctx.memory_facts = [
                f for f in ctx.memory_facts
                if isinstance(f, dict) and f.get("updated_at", "") >= cutoff_iso
            ]
            if len(ctx.memory_facts) < original_len:
                ctx.memory_updated_at = now
                ctx.save(update_fields=["memory_facts", "memory_updated_at"])
                facts_pruned += original_len - len(ctx.memory_facts)

        logger.info(
            "sweep_memory_notes: priority_decayed=%d archived=%d episodes_trimmed=%d facts_pruned=%d",
            updated_priority, archived_count, episodes_trimmed, facts_pruned,
        )
        return {
            "status": "success",
            "priority_decayed": updated_priority,
            "archived": archived_count,
            "episodes_trimmed": episodes_trimmed,
            "facts_pruned": facts_pruned,
        }
    except Exception as exc:
        logger.error("sweep_memory_notes failed: %s", exc, exc_info=True)
        return {"status": "error", "reason": str(exc)}


def _prune_related_facts(ctx, note):
    """Remove memory_facts whose content strongly overlaps with an archived note."""
    if not ctx.memory_facts:
        return False
    note_tokens = _tokenize_for_dedup(note.content)
    if not note_tokens:
        return False
    surviving = []
    for fact in ctx.memory_facts:
        if not isinstance(fact, dict):
            continue
        fact_text = f"{fact.get('key', '')} {fact.get('value', '')}"
        fact_tokens = _tokenize_for_dedup(fact_text)
        # If >50% of fact tokens appear in the archived note, prune it
        if fact_tokens and len(fact_tokens & note_tokens) / len(fact_tokens) > 0.5:
            continue
        surviving.append(fact)
    if len(surviving) < len(ctx.memory_facts):
        ctx.memory_facts = surviving
        return True
    return False


def _archive_note_to_episode(note, reason=""):
    """Compress a note into episodic memory and mark as archived."""
    ctx = note.room_context
    episode = {
        "summary": f"[{note.get_note_type_display()}] {note.content}"[:300],
        "date": note.created_at.strftime("%Y-%m-%d"),
        "importance": note.priority,
        "updated_at": timezone.now().isoformat(),
    }
    if reason:
        episode["summary"] += f" ({reason})"
        episode["summary"] = episode["summary"][:300]

    episodes = list(ctx.memory_episodes or [])
    episodes.append(episode)
    if len(episodes) > 50:
        episodes = episodes[-50:]
    ctx.memory_episodes = episodes
    ctx.memory_updated_at = timezone.now()

    # Prune memory_facts related to the archived note
    update_fields = ["memory_episodes", "memory_updated_at"]
    if _prune_related_facts(ctx, note):
        update_fields.append("memory_facts")
    ctx.save(update_fields=update_fields)

    note.is_archived = True
    note.last_accessed_at = timezone.now()
    note.save(update_fields=["is_archived", "last_accessed_at", "updated_at"])


def _encrypt_message_for_room(room: Chatroom, content: str) -> Optional[Dict[str, str]]:
    return encrypt_content_for_room(room, content)


_SIGNAL_TTL_SECONDS = 60 * 60 * 48
_SIGNAL_CATEGORY_MAP = {
    "create_itinerary": "travel",
    "send_email": "communication",
    "send_whatsapp": "communication",
    "send_message": "communication",
    "set_reminder": "productivity",
    "search_info": "research",
    "workflow_run": "automation",
}


def _signal_cache_key(room_id: int, user_id: int) -> str:
    return f"proactive:signals:{room_id}:{user_id}"


def get_proactive_signals(room_id: int, user_id: int) -> Dict[str, Any]:
    return cache.get(_signal_cache_key(room_id, user_id)) or {}


def update_proactive_signals(room_id: int, user_id: int, action: str) -> Dict[str, Any]:
    if not room_id or not user_id or not action:
        return {}
    key = _signal_cache_key(room_id, user_id)
    signals = cache.get(key) or {}
    counts = signals.get("counts", {})
    categories = signals.get("categories", {})
    counts[action] = counts.get(action, 0) + 1
    category = _SIGNAL_CATEGORY_MAP.get(action)
    if category:
        categories[category] = categories.get(category, 0) + 1
    signals.update({
        "counts": counts,
        "categories": categories,
        "last_action": action,
        "last_action_at": timezone.now().isoformat(),
    })
    cache.set(key, signals, timeout=_SIGNAL_TTL_SECONDS)
    return signals


def _get_proactive_settings(user) -> Dict[str, Any]:
    prefs = {}
    if hasattr(user, "profile") and user.profile:
        prefs = user.profile.notification_preferences or {}
    return {
        "enabled": prefs.get("proactive_assistant_enabled", True),
        "nudge_frequency": prefs.get("nudge_frequency", "low"),
        "snoozed_until": prefs.get("proactive_snooze_until"),
    }


def _proactive_allowed(user) -> bool:
    settings_flag = getattr(settings, "PROACTIVE_ASSISTANT_ENABLED", True)
    if not settings_flag:
        return False
    prefs = _get_proactive_settings(user)
    if not prefs.get("enabled", True):
        return False
    snoozed_until = prefs.get("snoozed_until")
    if snoozed_until:
        try:
            until = datetime.fromisoformat(str(snoozed_until))
            if until.tzinfo is None:
                until = timezone.make_aware(until)
            if timezone.now() < until:
                return False
        except Exception:
            pass
    try:
        if hasattr(user, 'profile') and not user.profile.ai_personalization_enabled:
            return False
    except Exception:
        pass
    return True


def _nudge_gap_minutes(frequency: str) -> int:
    mapping = {
        "low": 360,
        "medium": 120,
        "high": 30,
    }
    return mapping.get(str(frequency).lower(), 360)


def _build_nudge_message(user, room: Chatroom, signals: Optional[Dict[str, Any]] = None) -> Tuple[Optional[str], Optional[str]]:
    signals = signals or get_proactive_signals(room.id, user.id)
    counts = signals.get("counts", {})
    categories = signals.get("categories", {})

    if categories.get("communication", 0) >= 3 and counts.get("workflow_run", 0) == 0:
        return "Based on your recent updates, want me to automate those messages as a workflow?", "communication_automation"
    if counts.get("set_reminder", 0) >= 3:
        return "You have been setting reminders lately. Want a recurring workflow instead?", "recurring_reminders"

    try:
        from payments.models import PaymentRequest
        from workflows.models import UserWorkflow
    except Exception:
        PaymentRequest = None
        UserWorkflow = None

    has_workflow = UserWorkflow.objects.filter(user=user).exists() if UserWorkflow else False
    has_invoice = PaymentRequest.objects.filter(issuer=user).exists() if PaymentRequest else False
    has_reminder = Reminder.objects.filter(user=user).exists()

    if not has_workflow:
        return "Want me to set up a simple workflow for you? I can draft one based on what you're working on.", "no_workflow"
    if settings.PAYMENTS_ENABLED and not has_invoice:
        return "Need to get paid faster? I can create a quick invoice link you can share.", "no_invoice"
    if not has_reminder:
        return "Want me to set a reminder so nothing slips through the cracks?", "no_reminder"

    context = getattr(room, "context", None)
    if context and context.summary:
        return "Want me to turn this room summary into next steps or a checklist?", "summary_checklist"
    return None, None


@shared_task(ignore_result=True)
def schedule_idle_nudge(room_id: int, user_id: int):
    try:
        user = User.objects.filter(id=user_id).first()
        room = Chatroom.objects.filter(id=room_id).first()
        if not user or not room:
            return {"status": "skipped", "reason": "missing_user_or_room"}
        if not _proactive_allowed(user):
            return {"status": "skipped", "reason": "disabled"}

        now = timezone.now()
        last_activity_key = f"proactive:last_activity:{room_id}:{user_id}"
        cache.set(last_activity_key, now.isoformat(), timeout=60 * 60 * 24)

        idle_minutes = getattr(settings, "PROACTIVE_IDLE_MINUTES", 10)
        pending_key = f"proactive:pending:{room_id}:{user_id}"
        pending_until = cache.get(pending_key)
        if pending_until:
            return {"status": "skipped", "reason": "pending_exists"}

        scheduled_at = now + timedelta(minutes=idle_minutes)
        cache.set(pending_key, scheduled_at.isoformat(), timeout=(idle_minutes * 60) + 60)
        send_idle_nudge.apply_async(
            (room_id, user_id, scheduled_at.isoformat()),
            countdown=idle_minutes * 60,
        )
        return {"status": "scheduled", "run_at": scheduled_at.isoformat()}
    except Exception as exc:
        logger.error(f"Idle nudge schedule failed: {exc}")
        logger.error(traceback.format_exc())
        return {"status": "error", "reason": str(exc)}


@shared_task(bind=True, max_retries=1, default_retry_delay=60, ignore_result=True)
def send_idle_nudge(self, room_id: int, user_id: int, scheduled_at_iso: str):
    try:
        user = User.objects.filter(id=user_id).first()
        room = Chatroom.objects.filter(id=room_id).first()
        if not user or not room:
            return {"status": "skipped", "reason": "missing_user_or_room"}
        if not _proactive_allowed(user):
            return {"status": "skipped", "reason": "disabled"}

        last_activity_key = f"proactive:last_activity:{room_id}:{user_id}"
        last_activity_iso = cache.get(last_activity_key)
        if last_activity_iso:
            last_activity = datetime.fromisoformat(last_activity_iso)
            scheduled_at = datetime.fromisoformat(scheduled_at_iso)
            if last_activity > scheduled_at:
                cache.delete(f"proactive:pending:{room_id}:{user_id}")
                return {"status": "skipped", "reason": "recent_activity"}

        prefs = _get_proactive_settings(user)
        gap_minutes = _nudge_gap_minutes(prefs.get("nudge_frequency", "low"))
        last_nudge_key = f"proactive:last_nudge:{room_id}:{user_id}"
        last_nudge_iso = cache.get(last_nudge_key)
        if last_nudge_iso:
            last_nudge = timezone.datetime.fromisoformat(last_nudge_iso)
            if (timezone.now() - last_nudge).total_seconds() < gap_minutes * 60:
                cache.delete(f"proactive:pending:{room_id}:{user_id}")
                return {"status": "skipped", "reason": "rate_limited"}

        signals = get_proactive_signals(room_id, user_id)
        message_text, reason = _build_nudge_message(user, room, signals=signals)
        if not message_text:
            cache.delete(f"proactive:pending:{room_id}:{user_id}")
            return {"status": "skipped", "reason": "no_message"}

        dismissed_key = f"proactive:dismissed:{room_id}:{user_id}"
        dismissed = cache.get(dismissed_key) or []
        if reason and reason in dismissed:
            cache.delete(f"proactive:pending:{room_id}:{user_id}")
            return {"status": "skipped", "reason": "dismissed"}

        try:
            if not _post_while_here(room, user_id, message_text, ORIGIN_NUDGE):
                cache.delete(f"proactive:pending:{room_id}:{user_id}")
                return {"status": "skipped", "reason": "not_in_room"}
        except KaziMessageError:
            cache.delete(f"proactive:pending:{room_id}:{user_id}")
            return {"status": "skipped", "reason": "encryption_failed"}

        cache.set(last_nudge_key, timezone.now().isoformat(), timeout=60 * 60 * 24)
        if reason:
            cache.set(
                f"proactive:last_reason:{room_id}:{user_id}",
                reason,
                timeout=60 * 60 * 24,
            )
        cache.delete(f"proactive:pending:{room_id}:{user_id}")
        return {"status": "sent"}
    except Exception as exc:
        logger.error(f"Idle nudge failed: {exc}")
        logger.error(traceback.format_exc())
        cache.delete(f"proactive:pending:{room_id}:{user_id}")
        return {"status": "error", "reason": str(exc)}
