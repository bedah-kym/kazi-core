"""Kazi's own voice in the chat: the sound stays on this server, a message carries it with its words (#574)."""
from __future__ import annotations

import uuid

from django.core.files.base import ContentFile

from orchestration.security_policy import redact_sensitive_text

from .kazi_messages import ORIGIN_VOICE_NOTE, kazi_sounds, persist_kazi_message
from .models import Chatroom, Message

# What every browser we support plays, and the file name each kind is served by (chatbot/uploads.py).
EXTENSIONS = {"mp3": ".mp3", "wav": ".wav", "opus": ".ogg"}


class NoSuchRoom(Exception):
    """The person is not, or no longer, in the room."""


def words_to_say(text, hide=redact_sensitive_text) -> str:
    """The words of a voice note, hidden as in a written reply, so that what is said and what is shown agree."""
    return hide(str(text or "")).strip()


def chat_of_workflow(workflow, user_id):
    """The chat a workflow was made in: a run that a schedule or a webhook started names no chat of its own."""
    from workflows.models import UserWorkflow

    workflow_id = workflow.get("id") if isinstance(workflow, dict) else None
    if not workflow_id:
        return None
    return UserWorkflow.objects.filter(pk=workflow_id, user_id=user_id).values_list("created_from_room_id", flat=True).first()


def save_sound(room_id: int, audio: bytes, kind: str) -> str:
    """Keep a sound with the room's files. Returns its path."""
    return kazi_sounds.save(f"ai_speech/{room_id}/{uuid.uuid4().hex}{EXTENSIONS[kind]}", ContentFile(audio))


def voice_note_is_there(room_id, message_id) -> bool:
    """The message is in the room and its sound is on the disk. Whether it was played is not known."""
    path = Message.objects.filter(pk=message_id, chatroom=room_id).values_list("audio_url", flat=True).first()
    return bool(path) and kazi_sounds.exists(path)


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
        kazi_sounds.delete(path)
        raise
