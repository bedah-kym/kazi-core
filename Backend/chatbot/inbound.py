"""The one inbound door for a human message (TB-1, #368).

Every channel (the web socket, Telegram, later voice) calls
``submit_user_message``. The door validates, checks membership before writing
anything, encrypts with the room key, saves the Message and its room link
inside one transaction (with the caller's ``within_txn`` hook), then fans out
to the room and queues or runs the turn.
"""
from __future__ import annotations

import contextvars
import json
import logging
import re
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Callable, Dict, Optional

from asgiref.sync import sync_to_async
from channels.layers import get_channel_layer
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone
from django_redis import get_redis_connection

from . import context_summary
from .dispatch import dispatch_task
from .history import message_to_dict
from .kazi_messages import (
    ORIGIN_ADMIN_ACK,
    KaziMessageError,
    encrypt_for_room,
    persist_kazi_message,
)
from .models import Chatroom, Member, Message, ModerationBatch, UserModerationStatus
from .stream_protocol import message_created_frame, send_group, turn_queued_frame
from .tasks import moderate_message_batch
from .transcript import strip_wake_word
from .turn_runner import (
    QUEUE_FULL_NOTICE,
    QUEUED_NOTICE,
    RECORD_FAILED_NOTICE,
    enqueue_turn,
    get_turn_runner,
    persist_turn_notice,
    queue_cap,
    run_immediate_directives,
)

logger = logging.getLogger(__name__)
User = get_user_model()

ADMIN_MENTION_RE = re.compile(r'^@admin(?=$|[\s,:;.!?])', re.IGNORECASE)
ADMIN_PERSONA_REQUEST_RE = re.compile(
    r'^@admin\s+request\s+persona\s+"([^"]+)"(?:\s*[-–—]\s*"?([^"]*)"?)?',
    re.IGNORECASE,
)

KEY_ROTATION_INTERVAL_SECONDS = 36000 * 10
MESSAGES_BEFORE_ROTATION = 1000
_ROTATION_STATE: Dict[Any, tuple] = {}

_moderation_store_warned = False


@dataclass
class InboundResult:
    code: str = "success"
    message: Optional[Message] = None
    message_json: Optional[dict] = None
    position: Optional[int] = None
    active: Optional[bool] = None
    turn: Any = None


@dataclass
class _Transport:
    channel_layer: Any = None
    channel_name: Optional[str] = None
    socket_echo: Optional[Callable] = None
    enqueue_turn: Optional[Callable] = None


_TRANSPORT: contextvars.ContextVar[Optional[_Transport]] = contextvars.ContextVar(
    "inbound_transport", default=None,
)


@contextmanager
def bind_transport(
    *, channel_layer=None, channel_name=None, socket_echo=None, enqueue_turn=None,
):
    token = _TRANSPORT.set(_Transport(
        channel_layer=channel_layer, channel_name=channel_name,
        socket_echo=socket_echo, enqueue_turn=enqueue_turn,
    ))
    try:
        yield
    finally:
        _TRANSPORT.reset(token)


def _channel_layer(transport: Optional[_Transport]):
    if transport is not None and transport.channel_layer is not None:
        return transport.channel_layer
    return get_channel_layer()


def _enqueue(**kwargs):
    transport = _TRANSPORT.get()
    func = (
        transport.enqueue_turn
        if transport is not None and transport.enqueue_turn is not None
        else enqueue_turn
    )
    return func(**kwargs)


def _moderation_store_is_redis() -> bool:
    try:
        backend = str((settings.CACHES.get("default") or {}).get("BACKEND", ""))
    except Exception:
        return False
    return "RedisCache" in backend


def _user_is_muted(user, room_id) -> bool:
    try:
        status = UserModerationStatus.objects.get(user=user, room_id=room_id)
        return status.is_muted
    except UserModerationStatus.DoesNotExist:
        return False


async def _rate_limit_allows(user_id) -> bool:
    rate_limit = 30
    current_minute = timezone.now().strftime("%Y-%m-%d-%H-%M")
    cache_key = f"rate_limit:{user_id}:{current_minute}"
    current = cache.get(cache_key, 0)
    if current is None:
        raise RuntimeError("rate limit store unavailable")
    if current >= rate_limit:
        return False
    if cache.set(cache_key, current + 1, 60) is False:
        raise RuntimeError("rate limit store unavailable")
    return True


def _room_members(room) -> list:
    return list(room.participants.select_related("User"))


def _check_key_rotation(room) -> None:
    now = timezone.now()
    count, last = _ROTATION_STATE.get(room.pk, (0, now))
    count += 1
    if (
        (now - last).total_seconds() >= KEY_ROTATION_INTERVAL_SECONDS
        or count >= MESSAGES_BEFORE_ROTATION
    ):
        room.refresh_from_db(fields=["encryption_key"])
        count, last = 0, now
    _ROTATION_STATE[room.pk] = (count, last)


def _prepare_encrypted_payload(room, content, via) -> Optional[dict]:
    key = getattr(room, "encryption_key", "") or ""
    if key and not key.startswith("enc:"):
        room.save(update_fields=["encryption_key"])
    _check_key_rotation(room)
    return encrypt_for_room(room, {
        "content": content,
        "timestamp": str(timezone.now()),
        "via": via,
    })


async def _buffer_message_for_moderation(room, room_id, message_id) -> bool:
    if not getattr(settings, "MODERATION_ENABLED", False):
        return False
    if hasattr(room, "moderation_enabled") and not room.moderation_enabled:
        return False
    if not _moderation_store_is_redis():
        global _moderation_store_warned
        if not _moderation_store_warned:
            logger.warning(
                "Moderation is enabled but the default cache is not Redis; "
                "message buffering is skipped. Use the full profile or set "
                "MODERATION_ENABLED=0."
            )
            _moderation_store_warned = True
        return False
    redis = get_redis_connection("default")
    buffer_key = f"message_buffer:{room_id}"
    await sync_to_async(redis.lpush)(buffer_key, message_id)
    buffer_size = await sync_to_async(redis.llen)(buffer_key)
    batch_size = getattr(settings, "MODERATION_BATCH_SIZE", 10)
    if buffer_size < batch_size:
        return False
    message_ids = await sync_to_async(redis.lrange)(buffer_key, 0, -1)
    message_ids = [mid.decode() if isinstance(mid, bytes) else mid for mid in message_ids]

    def _create_batch():
        return ModerationBatch.objects.create(
            room=room, message_ids=json.dumps(message_ids), status="pending",
        )

    batch = await sync_to_async(_create_batch)()
    await sync_to_async(redis.delete)(buffer_key)
    if dispatch_task(moderate_message_batch, batch.id):
        logger.info("Triggered moderation batch %s for room %s", batch.id, room_id)
    else:
        logger.info(
            "Moderation batch %s for room %s left for the periodic sweep",
            batch.id, room_id,
        )
    return True


async def _schedule_idle_nudge(room_id, user_id, user) -> None:
    last_activity_key = f"proactive:last_activity:{room_id}:{user_id}"
    cache.set(last_activity_key, timezone.now().isoformat(), timeout=60 * 60 * 24)
    pending_key = f"proactive:pending:{room_id}:{user_id}"
    if cache.get(pending_key):
        return
    try:
        if user is None:
            user = await sync_to_async(User.objects.get)(id=user_id)
        workspace = await sync_to_async(lambda: user.workspace)()
        if not workspace.should_use_idle_nudges():
            logger.debug("Idle nudges disabled for user %s (%s)", user_id, workspace.plan)
            return
    except Exception as exc:
        logger.warning("Error checking workspace for idle nudge: %s", exc)
        return
    from .tasks import schedule_idle_nudge

    dispatch_task(schedule_idle_nudge, room_id, user_id)


async def _send_plain_ai_message(room, text: str, layer) -> None:
    def _persist():
        return persist_kazi_message(
            room,
            content=text,
            origin=ORIGIN_ADMIN_ACK,
            channel_layer=layer,
        )

    try:
        await sync_to_async(_persist)()
    except KaziMessageError:
        logger.warning("Admin acknowledgement not saved: room key unavailable")


async def _handle_admin_escalation(room, room_id, message_content, member_user, layer) -> None:
    cooldown_key = f"admin_escalation:{member_user.id}"
    if not cache.add(cooldown_key, 1, timeout=300):
        await _send_plain_ai_message(
            room,
            "You recently contacted the admin. Please wait a few minutes before "
            "sending another request.",
            layer,
        )
        return

    def _notify():
        from django.contrib.auth import get_user_model as _get_user_model

        from notifications.services import NotificationService
        from workflows.models import PersonaRequest

        persona_match = ADMIN_PERSONA_REQUEST_RE.search(message_content)
        if persona_match:
            name = persona_match.group(1).strip()[:100]
            already_pending = PersonaRequest.objects.filter(
                user=member_user, name=name, status="pending",
            ).exists()
            if not already_pending:
                request_row = PersonaRequest.objects.create(
                    user=member_user,
                    room=room,
                    name=name,
                    description=(persona_match.group(2) or "").strip()[:1000],
                )
                logger.info(
                    "@admin persona request %s created in room %s",
                    request_row.id, room_id,
                )

        for admin_user in _get_user_model().objects.filter(
            is_superuser=True, is_active=True,
        ):
            NotificationService.notify(
                user=admin_user,
                event_type="message.mention",
                title=f"@admin from {member_user.username}",
                body=message_content[:500],
                related_room=room,
                metadata={"room_id": room_id, "from_user_id": member_user.id},
            )

    await sync_to_async(_notify)()
    if ADMIN_PERSONA_REQUEST_RE.search(message_content):
        ack = (
            "Persona request sent to the admin. You'll see it on your Personas "
            "page once reviewed."
        )
    else:
        ack = "Message sent to the admin. They'll see it in their inbox."
    await _send_plain_ai_message(room, ack, layer)


async def _persist_notice(room, text: str) -> None:
    try:
        await sync_to_async(persist_turn_notice)(room, text)
    except Exception as exc:
        logger.warning("Turn notice not saved: %s", type(exc).__name__)


async def _send_queued_frame(
    layer, room_group: str, turn, request_message_id: int, position: int,
    active: bool, user: str,
) -> None:
    depth = position - 1 + (1 if active else 0)
    try:
        await send_group(
            layer,
            room_group,
            {
                "type": "ai_stream_chunk",
                "chunk": QUEUED_NOTICE.format(position=position) + "\n\n",
                "is_final": False,
                "correlation_id": "",
                "v2": [turn_queued_frame(
                    turn.pk, position=position, depth=depth,
                    request_message_id=request_message_id, user=user,
                )],
            },
            kind="ai_stream_chunk",
            turn_id=str(turn.pk),
        )
    except Exception as exc:
        logger.debug("Queued frame skipped: %s", exc)


async def _resolve_user(user):
    if not getattr(user, "id", None):
        username = getattr(user, "username", None)
        if not username:
            return None, InboundResult("user_not_found")
        try:
            user = await sync_to_async(
                User.objects.filter(username=username).first
            )()
        except Exception as exc:
            logger.error("User lookup failed: %s", type(exc).__name__)
            return None, InboundResult("server_error")
        if not user:
            return None, InboundResult("user_not_found")
    return user, None


async def submit_user_message(
    room, user, text, *, via, reply_to=None, within_txn=None,
) -> InboundResult:
    """One inbound door: validate, save atomically, fan out, then queue/submit."""
    user, result = await _resolve_user(user)
    if result is not None:
        return result

    room_id = room.pk if isinstance(room, Chatroom) else room

    try:
        is_muted = await sync_to_async(_user_is_muted)(user, room_id)
    except Exception as exc:
        logger.error("Mute check failed: %s", type(exc).__name__)
        return InboundResult("server_error")
    if is_muted:
        return InboundResult("muted")

    try:
        allowed = await _rate_limit_allows(user.id)
    except Exception as exc:
        logger.error("Rate limit check failed: %s", type(exc).__name__)
        return InboundResult("server_error")
    if not allowed:
        return InboundResult("rate_limited")

    try:
        member = await sync_to_async(
            lambda: Member.objects.select_related("User").filter(User=user).first()
        )()
    except Exception as exc:
        logger.error("Member lookup failed: %s", type(exc).__name__)
        return InboundResult("server_error")
    if member is None:
        return InboundResult("not_member")

    message_content = (text or "").strip()
    if not message_content or len(message_content) > 5000:
        return InboundResult("invalid_content")

    try:
        room_obj = await sync_to_async(
            lambda: Chatroom.objects.filter(id=room_id).first()
        )()
    except Exception as exc:
        logger.error("Room lookup failed: %s", type(exc).__name__)
        return InboundResult("server_error")
    if room_obj is None:
        return InboundResult("room_not_found")

    try:
        room_members = await sync_to_async(_room_members)(room_obj)
    except Exception as exc:
        logger.warning("Room membership lookup failed: %s", type(exc).__name__)
        return InboundResult("not_authorized")
    if member not in room_members:
        return InboundResult("not_authorized")

    kazi_member = next(
        (m for m in room_members if m.User.username == "kazi"), None,
    )
    human_members = [m for m in room_members if m.User.username != "kazi"]
    is_ai_room = bool(kazi_member) and len(human_members) == 1

    try:
        encrypted = await sync_to_async(_prepare_encrypted_payload)(
            room_obj, message_content, via,
        )
    except Exception as exc:
        logger.error("Encryption error: %s", type(exc).__name__)
        return InboundResult("encryption_failed")
    if not encrypted:
        return InboundResult("encryption_failed")

    timestamp = timezone.now()
    payload = json.dumps({"data": encrypted["data"], "nonce": encrypted["nonce"]})

    def _write():
        with transaction.atomic():
            message = Message.objects.create(
                member=member,
                content=payload,
                timestamp=timestamp,
                parent_id=reply_to,
            )
            room_obj.chats.add(message)
            if within_txn is not None:
                within_txn()
            return message

    message = await sync_to_async(_write)()

    try:
        await _buffer_message_for_moderation(room_obj, room_id, message.id)
    except Exception as exc:
        logger.error("Moderation buffering failed: %s", type(exc).__name__)
        return InboundResult("server_error", message=message)

    transport = _TRANSPORT.get()
    layer = _channel_layer(transport)
    try:
        message_json = await sync_to_async(message_to_dict)(room_obj, message)
        if transport is not None and transport.socket_echo is not None:
            await transport.socket_echo(message, message_json)
        await send_group(
            layer,
            f"chat_{room_obj.id}_v2",
            {
                "type": "stream_v2",
                "frames": [message_created_frame(message_json, message.turn_id)],
                "skip_channel": transport.channel_name if transport is not None else None,
            },
            kind="message.created",
            room_id=room_obj.id,
            user_id=user.id,
        )
    except Exception as exc:
        logger.error("Message echo failed: %s", type(exc).__name__)
        return InboundResult("server_error", message=message)

    try:
        from notifications.services import NotificationService

        await sync_to_async(NotificationService.notify_room_message)(
            user, room_obj, message, participants=room_members,
        )
    except Exception as exc:
        logger.debug("Room notification dispatch skipped: %s", exc)

    try:
        await sync_to_async(context_summary.schedule_context_summary)(
            room_obj.id, message.id,
        )
    except Exception as exc:
        logger.warning("Context summary refresh skipped: %s", exc)

    try:
        await _schedule_idle_nudge(room_obj.id, user.id, user)
    except Exception as exc:
        logger.warning("Idle nudge schedule skipped: %s", exc)

    if ADMIN_MENTION_RE.search(message_content):
        try:
            await _handle_admin_escalation(
                room_obj, room_obj.id, message_content, user, layer,
            )
        except Exception as exc:
            logger.error("Admin escalation failed: %s", type(exc).__name__)
            return InboundResult("server_error", message=message)
        return InboundResult("success", message=message, message_json=message_json)

    try:
        should_route_ai = False
        ai_query = None
        addressed = strip_wake_word(message_content)
        if addressed is not None:
            ai_query = addressed
            should_route_ai = True
        elif is_ai_room:
            ai_query = message_content.strip()
            should_route_ai = True

        if should_route_ai and ai_query:
            immediate = await run_immediate_directives(
                query=ai_query,
                user_id=user.id,
                room_id=room_obj.id,
                username=user.username,
            )
            if immediate is not None:
                await _persist_notice(room_obj, immediate)
                return InboundResult("success", message=message, message_json=message_json)

            cap = queue_cap()
            try:
                queued = await sync_to_async(_enqueue)(
                    room_id=room_obj.id,
                    user_id=user.id,
                    request_message_id=message.id,
                    cap=cap,
                )
            except Exception as exc:
                logger.warning("Turn could not be recorded: %s", type(exc).__name__)
                await _persist_notice(room_obj, RECORD_FAILED_NOTICE)
                return InboundResult("success", message=message, message_json=message_json)
            if queued is None:
                await _persist_notice(room_obj, QUEUE_FULL_NOTICE.format(cap=cap))
                return InboundResult("success", message=message, message_json=message_json)
            turn, position, active = queued
            if active or position > 1:
                await _send_queued_frame(
                    layer, f"chat_{room_obj.id}", turn, message.id,
                    position, active, user.username,
                )
            await get_turn_runner().submit(room_obj.id, user.id)
            return InboundResult(
                "success", message=message, message_json=message_json,
                position=position, active=active, turn=turn,
            )
    except Exception as exc:
        logger.error("Inbound routing failed: %s", type(exc).__name__)
        return InboundResult("server_error", message=message)

    return InboundResult("success", message=message, message_json=message_json)
