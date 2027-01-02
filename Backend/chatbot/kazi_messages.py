"""The one door every Kazi-authored message goes through (#219, T-A4).

A message the assistant writes is persisted with the room key, labelled with
where it came from, linked to its Turn when there is one, and broadcast as
``ai_message_saved`` (and ``message.created`` for a v2 socket, out of a turn).
Callers never build a Kazi ``Message`` themselves.

``origin`` tells the transcript how to replay the row: ``turn`` and
``voice_note`` are the assistant speaking, everything else (a reminder, an idle nudge, an ``@admin``
acknowledgement, a welcome, who came or went, a linked room) is a note the harness wrote.
"""
from __future__ import annotations

import json
import logging
import os
from base64 import b64decode, b64encode
from typing import Any, Dict, Optional

from channels.layers import get_channel_layer
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from django.contrib.auth import get_user_model
from django.core.files.storage import FileSystemStorage
from django.utils import timezone

from users.encryption import TokenEncryption

from .models import Chatroom, Member, Message
from .stream_protocol import message_created_frame, send_group_sync

logger = logging.getLogger(__name__)
User = get_user_model()

KAZI_USERNAME = "kazi"
ORIGIN_TURN = "turn"
ORIGIN_REMINDER = "reminder"
ORIGIN_NUDGE = "nudge"
ORIGIN_ADMIN_ACK = "admin_ack"
ORIGIN_WELCOME = "welcome"
ORIGIN_TURN_NOTICE = "turn_notice"
ORIGIN_VOICE_NOTE = "voice_note"
ORIGIN_PEOPLE = "people"
ORIGIN_LINKS = "links"
ORIGINS = frozenset({
    ORIGIN_TURN,
    ORIGIN_REMINDER,
    ORIGIN_NUDGE,
    ORIGIN_ADMIN_ACK,
    ORIGIN_WELCOME,
    ORIGIN_TURN_NOTICE,
    ORIGIN_VOICE_NOTE,
    ORIGIN_PEOPLE,
    ORIGIN_LINKS,
})

# Narration is kept for the record but never replayed to the model, so its
# stored copy is capped. The end is what the reader needs when it is cut.
NARRATION_MAX_CHARS = 4000

_KAZI_DEFAULTS = {
    "first_name": "Kazi",
    "last_name": "AI",
    "is_active": True,
    "email": "kazi@kwikchat.ai",
}


class KaziMessageError(Exception):
    """The message could not be persisted (the room key is unavailable)."""


def get_kazi_user():
    """The Kazi User, created with its bot defaults when missing."""
    return User.objects.get_or_create(username=KAZI_USERNAME, defaults=_KAZI_DEFAULTS)


def get_kazi_member() -> Member:
    """The Kazi Member, tolerating legacy duplicate Member rows."""
    kazi_user, _ = get_kazi_user()
    member = Member.objects.filter(User=kazi_user).first()
    if member is None:
        member = Member.objects.create(User=kazi_user)
    return member


def _encode_base64(data: bytes) -> str:
    return b64encode(data).decode("utf-8").rstrip("=") + "=" * (-len(data) % 4)


def room_cipher(room: Chatroom) -> Optional[AESGCM]:
    """The AES-GCM cipher for ``room``'s key, or None when the key is unusable."""
    key = getattr(room, "encryption_key", "") or ""
    if key.startswith("enc:"):
        key = TokenEncryption.safe_decrypt(key[4:], default=None)
    if not key:
        return None
    try:
        return AESGCM(b64decode(key.encode("utf-8")))
    except Exception as exc:
        logger.warning("Kazi message: room key could not be used (%s)", exc)
        return None


def _ensure_room_key(room: Chatroom) -> None:
    if not getattr(room, "encryption_key", ""):
        room.refresh_from_db(fields=["encryption_key"])  # another line may have made one since
    if not getattr(room, "encryption_key", ""):
        room.save(update_fields=["encryption_key"])  # the rest of a room loaded earlier may be old


def encrypt_for_room(room: Chatroom, payload: Dict[str, Any]) -> Optional[Dict[str, str]]:
    """Encrypt ``payload`` with ``room``'s key as the stored ``data``/``nonce`` pair."""
    cipher = room_cipher(room)
    if cipher is None:
        _ensure_room_key(room)
        cipher = room_cipher(room)
    if cipher is None:
        return None
    nonce = os.urandom(12)
    encrypted = cipher.encrypt(nonce, json.dumps(payload).encode("utf-8"), None)
    return {"data": _encode_base64(encrypted), "nonce": _encode_base64(nonce)}


def encrypt_content_for_room(room: Chatroom, content: str) -> Optional[Dict[str, str]]:
    """Encrypt a plain content string the way reminders and nudges always did."""
    return encrypt_for_room(room, {"content": content, "timestamp": str(timezone.now())})


# On this server's disk also when files go to cloud storage: chatbot/uploads.py checks the room, a cloud link does not.
kazi_sounds = FileSystemStorage(base_url="/uploads/")


def spoken_fields(message: Message) -> Dict[str, Any]:
    """The sound of a message Kazi wrote: a voice note it made, or a reply read aloud. Its text is its words."""
    if not message.has_ai_voice or not message.audio_url:
        return {}
    return {"spoken_url": kazi_sounds.url(message.audio_url)}


def about_fields(origin: Any) -> Dict[str, str]:
    """Tells a page that the people or the links of the room changed, without reading the words."""
    return {"about": origin} if origin in (ORIGIN_PEOPLE, ORIGIN_LINKS) else {}


def _default_frame(
    message: Message, content: str, turn_continues: bool = False, origin: str = "",
) -> Dict[str, Any]:
    frame = {
        "id": message.id,
        "member": KAZI_USERNAME,
        "content": content,
        "timestamp": str(message.timestamp),
        "parent_id": message.parent_id,
        **spoken_fields(message),
        **about_fields(origin),
    }
    if turn_continues:
        frame["turn_continues"] = True
    return frame


def broadcast_kazi_message(
    room: Chatroom, message: Message, content: str, *,
    channel_layer: Any = None, turn_continues: bool = False,
    in_turn: bool = False, origin: str = "", link: Optional[Dict[str, Any]] = None,
) -> None:
    """Push one already-persisted Kazi message to the room's sockets.

    ``link`` never leaves the server: each socket uses it to find the words for its own reader.

    A turn's own save (``in_turn``) is named by the turn's terminal, so it stays
    a v1-only group message that a v2 socket receives as the interim pass-through.
    Anything else is a ``message.created`` for v2 sockets, in the same group
    message as v1's unchanged ``ai_message_saved``, through the bounded sender.
    """
    try:
        layer = channel_layer if channel_layer is not None else get_channel_layer()
        if layer is None:
            return
        frame = _default_frame(message, content, turn_continues, origin)
        event: Dict[str, Any] = {"type": "ai_message_saved", "message": frame}
        if link:
            event["link"] = link
        if not in_turn:
            event["v2"] = [message_created_frame(frame, message.turn_id)]
            event["v2_pass"] = False  # nosec B105 - a v2 render flag, not a password
        send_group_sync(
            layer,
            f"chat_{room.id}",
            event,
            kind="ai_message_saved" if in_turn else "message.created",
            room_id=room.id,
            turn_id=str(message.turn_id or ""),
        )
    except Exception as exc:
        logger.warning("Kazi message realtime push failed: %s", exc)


def persist_kazi_message(
    room: Chatroom,
    *,
    content: str,
    origin: str,
    turn: Any = None,
    model_text: str = "",
    harness_text: str = "",
    narration_text: str = "",
    tools: Any = None,
    by: Optional[int] = None,
    broadcast: bool = True,
    channel_layer: Any = None,
    turn_continues: bool = False,
    sound: str = "",
    link: Optional[Dict[str, Any]] = None,
    untrusted: bool = False,
) -> Message:
    """Persist and broadcast one Kazi-authored message.

    ``untrusted``: this run read untrusted text, which the reply may repeat (#636).

    ``sound`` is the storage path of the message read aloud. ``link`` says which room
    a line about a link means, and who made it (chatbot/room_links.py).

    ``origin`` is stored with the message so the transcript can decide whether
    it was the assistant speaking (``turn``) or a harness note. ``turn`` may be
    a Turn instance or its id. For a turn reply, ``model_text``, ``harness_text``,
    ``tools`` and ``by`` are stored exactly as the transcript expects them.
    """
    if origin not in ORIGINS:
        raise ValueError(f"unknown Kazi message origin: {origin!r}")
    if not isinstance(content, str) or not content.strip():
        raise ValueError("a Kazi message needs content")

    payload: Dict[str, Any] = {
        "content": content,
        "timestamp": str(timezone.now()),
        "origin": origin,
    }
    if origin == ORIGIN_TURN:
        payload["model"] = model_text or ""
        if harness_text:
            payload["harness"] = harness_text
        if narration_text:
            payload["narration"] = narration_text[-NARRATION_MAX_CHARS:]
        if tools is not None:
            payload["tools"] = tools
        if by is not None:
            payload["by"] = by
        if untrusted:
            payload["untrusted"] = True
    else:
        if harness_text:
            payload["harness"] = harness_text
        if link:
            payload["link"] = link

    encrypted = encrypt_for_room(room, payload)
    if encrypted is None:
        raise KaziMessageError("the room has no usable encryption key")

    message = Message.objects.create(
        member=get_kazi_member(),
        content=json.dumps(encrypted),
        timestamp=timezone.now(),
        turn_id=getattr(turn, "pk", turn) or None,
        audio_url=sound or None,
        has_ai_voice=bool(sound),
    )
    room.chats.add(message)

    if broadcast:
        broadcast_kazi_message(
            room, message, content, channel_layer=channel_layer,
            turn_continues=turn_continues, in_turn=origin == ORIGIN_TURN, origin=origin, link=link,
        )
    return message
