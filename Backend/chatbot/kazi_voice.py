"""Kazi's own voice in the chat: the sound goes to the storage, a message carries it with its words (#574)."""
from __future__ import annotations

import uuid

from django.core.files.base import ContentFile
from django.core.files.storage import default_storage

from .kazi_messages import ORIGIN_VOICE_NOTE, persist_kazi_message
from .models import Chatroom, Message

# What every browser we support plays, and the file name each kind is served by (chatbot/uploads.py).
EXTENSIONS = {"mp3": ".mp3", "wav": ".wav", "opus": ".ogg"}


class NoSuchRoom(Exception):
    """The person is not, or no longer, in the room."""


def save_sound(room_id: int, audio: bytes, kind: str) -> str:
    """Keep a sound with the room's files. Returns its path in the storage."""
    return default_storage.save(f"ai_speech/{room_id}/{uuid.uuid4().hex}{EXTENSIONS[kind]}", ContentFile(audio))


def post_voice_note(room_id, user_id, words: str, audio: bytes, kind: str) -> Message:
    """Put a voice note from Kazi in the chat of a person who is in that room."""
    room = Chatroom.objects.filter(
        pk=room_id, participants__User_id=user_id, participants__User__is_active=True).first()
    if room is None:
        raise NoSuchRoom
    path = save_sound(room.id, audio, kind)
    try:
        return persist_kazi_message(room, content=words, origin=ORIGIN_VOICE_NOTE, sound=path)
    except Exception:
        default_storage.delete(path)
        raise
