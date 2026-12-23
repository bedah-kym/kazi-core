"""A voice note recorded in the chat: write it down once, then treat it like typed text (#475)."""
from __future__ import annotations

import asyncio
import logging
import os
import re
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

from asgiref.sync import sync_to_async

from . import tasks
from .history import decrypt_stored
from .inbound import _buffer_message_for_moderation, answer_saved_message, is_kazi_chat, room_and_members
from .models import VOICE_MESSAGE_PLACEHOLDER, VOICE_TRANSCRIPTION_FAILED_MARKER, Message
from .turn_runner import get_turn_runner, persist_turn_notice

logger = logging.getLogger(__name__)

MAX_CHARS = 5000  # as for a typed message
LISTEN_SECONDS = 60  # for one request to OpenAI
GIVE_UP_SECONDS = 90  # with the wait for a free ear
NOTES_AT_ONCE = 2  # for one person, in one process
NOT_SET_UP = "I can't listen to voice notes: no OpenAI key is set for this Kazi. Please type your message."
FAILED = "I couldn't turn your voice note into text, so I haven't answered it. Please send it again or type it."
NOTHING_HEARD = "I couldn't hear any words in your voice note. Please send it again or type it."
TOO_LONG = "Your voice note is too long for me to answer. Please send it in shorter parts."
TOO_MANY = "I'm still listening to your last voice notes, so I left this one out. Please send it again in a moment."
NOT_ANSWERED = "I wrote your voice note down, but couldn't start on an answer. Please send it again or type it."

# Nobody can say the "@" that calls Kazi in a room with more people. A bare "Kazi" does not
# count: it is also Swahili for "work".
_CALLED = re.compile(r"^(?:(?:hey|hi|hello|ok|okay|at)[\s,]+kazi\b|kazi(?=[,:;.!?]))[\s,:;.!?]*", re.IGNORECASE)

# Its own threads: slow notes must not take the shared ones that keep running turns and "stop" alive.
_ears = ThreadPoolExecutor(max_workers=4, thread_name_prefix="kazi-ear")
_listening: Counter = Counter()


class _NotSetUp(Exception):
    pass


def _hear(name, audio) -> str:
    openai = tasks._get_openai_module()
    if not openai or not os.environ.get("OPENAI_API_KEY"):
        raise _NotSetUp
    if audio[4:8] == b"ftyp":  # Safari records MP4 under the page's .webm name, and OpenAI goes by the name
        name = os.path.splitext(name)[0] + ".mp4"
    return tasks.speech_to_text(openai, (name, audio), timeout=LISTEN_SECONDS, max_retries=0).strip()


def _tell(room_id, message_id, problem) -> None:
    room, members = room_and_members(room_id)
    message = Message.objects.filter(pk=message_id).first()
    if room is None or message is None:
        return
    # Asked of the saved note, since a restart can come between the save and its answer.
    if decrypt_stored(room, message)[0] == VOICE_MESSAGE_PLACEHOLDER:
        Message.objects.filter(pk=message_id).update(voice_transcript=VOICE_TRANSCRIPTION_FAILED_MARKER)
        tasks.announce_transcript(room.id, message_id, VOICE_TRANSCRIPTION_FAILED_MARKER)
    if is_kazi_chat(members):  # people talking to each other did not ask Kazi anything
        persist_turn_notice(room, problem)


def _keep(room_id, message_id, text):
    room, members = room_and_members(room_id)
    message = Message.objects.select_related("member__User").get(pk=message_id)
    if not is_kazi_chat(members):
        text = _CALLED.sub("@kazi ", text).strip()
    tasks.keep_transcript(room, message, text)
    return message, text


async def _listen(room_id, user, message_id, name, audio) -> None:
    problem = FAILED
    try:
        text = await asyncio.wait_for(
            asyncio.get_running_loop().run_in_executor(_ears, _hear, name, audio), GIVE_UP_SECONDS)
        if text:
            message, text = await sync_to_async(_keep)(room_id, message_id, text)
            problem = NOT_ANSWERED
            if len(text) <= MAX_CHARS:
                result = await answer_saved_message(room_id, user, message, text)
                if result.code != "server_error" or result.turn_queued:
                    return
            else:  # the room can read it all the same, so it is moderated
                problem = TOO_LONG
                room, _members = await sync_to_async(room_and_members)(room_id)
                await _buffer_message_for_moderation(room, room_id, message_id)
        else:
            problem = NOTHING_HEARD
    except _NotSetUp:
        problem = NOT_SET_UP
    except asyncio.CancelledError:  # a restart
        await sync_to_async(_tell)(room_id, message_id, problem)
        raise
    except Exception as exc:
        # Its text can hold a part of the key.
        logger.error("Voice note %s was not answered: %s", message_id, type(exc).__name__)
    finally:
        _listening[user.id] -= 1
    await sync_to_async(_tell)(room_id, message_id, problem)


def listen(room_id, user, message_id, name, audio) -> None:
    """Start listening and return at once, so the person's socket stays free."""
    if _listening[user.id] >= NOTES_AT_ONCE:
        get_turn_runner().run_beside(sync_to_async(_tell)(room_id, message_id, TOO_MANY))
        return
    _listening[user.id] += 1
    get_turn_runner().run_beside(_listen(room_id, user, message_id, name, audio))
