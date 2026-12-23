"""A voice note recorded in the chat: write it down once, then treat it like typed text (#475)."""
from __future__ import annotations

import asyncio
import logging
import os
import re

from asgiref.sync import sync_to_async

from . import tasks
from .inbound import answer_saved_message, is_kazi_chat, room_and_members
from .models import VOICE_TRANSCRIPTION_FAILED_MARKER, Message
from .turn_runner import get_turn_runner, persist_turn_notice

logger = logging.getLogger(__name__)

MAX_CHARS = 5000  # as for a typed message
LISTEN_SECONDS = 60
NOT_SET_UP = "I can't listen to voice notes: no OpenAI key is set for this Kazi. Please type your message."
FAILED = "I couldn't turn your voice note into text, so I haven't answered it. Please send it again or type it."
NOTHING_HEARD = "I couldn't hear any words in your voice note. Please send it again or type it."
TOO_LONG = "Your voice note is too long for me to answer. Please send it in shorter parts."
NOT_ANSWERED = "I wrote your voice note down, but couldn't start on an answer. Please send it again or type it."

# Nobody can say the "@" that calls Kazi in a room with more people. A bare "Kazi" does not
# count: it is also Swahili for "work".
_CALLED = re.compile(r"^(?:(?:hey|hi|hello|ok|okay|at)[\s,]+kazi\b|kazi(?=[,:;.!?]))[\s,:;.!?]*", re.IGNORECASE)


class _NotSetUp(Exception):
    pass


def _hear(name, audio) -> str:
    openai = tasks._get_openai_module()
    if not openai or not os.environ.get("OPENAI_API_KEY"):
        raise _NotSetUp
    if audio[4:8] == b"ftyp":  # Safari records MP4 under the page's .webm name, and OpenAI goes by the name
        name = os.path.splitext(name)[0] + ".mp4"
    text = tasks.speech_to_text(openai, (name, audio), timeout=LISTEN_SECONDS, max_retries=1).strip()
    return _CALLED.sub("@kazi ", text).strip()


def _tell(room_id, message_id, problem, written_down) -> None:
    room, members = room_and_members(room_id)
    if room is None:
        return
    if not written_down:
        Message.objects.filter(pk=message_id).update(voice_transcript=VOICE_TRANSCRIPTION_FAILED_MARKER)
        tasks.announce_transcript(room.id, message_id, VOICE_TRANSCRIPTION_FAILED_MARKER)
    if is_kazi_chat(members):  # people talking to each other did not ask Kazi anything
        persist_turn_notice(room, problem)


def _keep(room_id, message_id, text) -> Message:
    room, _members = room_and_members(room_id)
    message = Message.objects.select_related("member__User").get(pk=message_id)
    tasks.keep_transcript(room, message, text)
    return message


async def _listen(room_id, user, message_id, name, audio) -> None:
    problem, written_down = FAILED, False
    try:
        text = await asyncio.to_thread(_hear, name, audio)
        if text:
            message = await sync_to_async(_keep)(room_id, message_id, text)
            problem, written_down = NOT_ANSWERED, True
            if len(text) <= MAX_CHARS:
                result = await answer_saved_message(room_id, user, message, text)
                if result.code != "server_error" or result.turn_queued:
                    return
            else:
                problem = TOO_LONG
        else:
            problem = NOTHING_HEARD
    except _NotSetUp:
        problem = NOT_SET_UP
    except asyncio.CancelledError:  # a restart
        await sync_to_async(_tell)(room_id, message_id, problem, written_down)
        raise
    except Exception as exc:
        # Its text can hold a part of the key.
        logger.error("Voice note %s was not answered: %s", message_id, type(exc).__name__)
    await sync_to_async(_tell)(room_id, message_id, problem, written_down)


def listen(room_id, user, message_id, name, audio) -> None:
    """Start listening and return at once, so the person's socket stays free."""
    get_turn_runner().run_beside(_listen(room_id, user, message_id, name, audio))
