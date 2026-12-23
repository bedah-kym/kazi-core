"""A voice note recorded in the chat: write it down once, then treat it like typed text (#475)."""
from __future__ import annotations

import asyncio
import logging
import os
import re
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from typing import Optional

from asgiref.sync import sync_to_async
from django.core.cache import cache
from django.core.files.storage import default_storage

from . import tasks
from .history import decrypt_stored, voice_again_key, voice_fields
from .inbound import _buffer_message_for_moderation, answer_saved_message, is_kazi_chat, room_and_members
from .models import VOICE_MESSAGE_PLACEHOLDER, VOICE_STATUS_MARKER, VOICE_TRANSCRIPTION_FAILED_MARKER, Message
from .transcript import strip_wake_word
from .turn_runner import get_turn_runner, persist_turn_notice

logger = logging.getLogger(__name__)

MAX_CHARS = 5000  # as for a typed message
LISTEN_SECONDS = 60  # for one request to OpenAI
GIVE_UP_SECONDS = 90  # with the wait for a free ear
NOTES_AT_ONCE = 2  # for one person, in each web process
NOT_SET_UP = "I can't listen to voice notes: no OpenAI key is set for this Kazi. Please type your message."
FAILED = "I couldn't turn your voice note into text, so I haven't answered it. Tap Try again on the note, or type it."
NOTHING_HEARD = "I couldn't hear any words in your voice note. Please send it again or type it."
TOO_LONG = "Your voice note is too long for me to answer. Please send it in shorter parts."
TOO_MANY = "I'm still listening to your last voice notes, so I left this one out. Tap Try again on it in a moment."
NOT_ANSWERED = "I wrote your voice note down, but couldn't start on an answer. Please send it again or type it."

# Nobody can say the "@" that calls Kazi in a room with more people. A bare "Kazi" does not
# count: it is also Swahili for "work".
_CALLED = re.compile(r"^(?:(?:hey|hi|hello|ok|okay|at)[\s,]+kazi\b|kazi(?=[,:;.!?]))[\s,:;.!?]*", re.IGNORECASE)

# Its own threads: slow notes must not take the shared ones that keep running turns and "stop" alive.
_ears = ThreadPoolExecutor(max_workers=4, thread_name_prefix="kazi-ear")
_listening: Counter = Counter()


class _NotSetUp(Exception):
    pass


def can_hear() -> bool:
    return bool(tasks._get_openai_module() and os.environ.get("OPENAI_API_KEY"))


def _hear(name, audio) -> str:
    openai = tasks._get_openai_module()
    if not can_hear():
        raise _NotSetUp
    if audio[4:8] == b"ftyp":  # Safari records MP4 under the page's .webm name, and OpenAI goes by the name
        name = os.path.splitext(name)[0] + ".mp4"
    return tasks.speech_to_text(openai, (name, audio), timeout=LISTEN_SECONDS, max_retries=0).strip()


async def _heard(name, audio) -> str:
    return await asyncio.wait_for(
        asyncio.get_running_loop().run_in_executor(_ears, _hear, name, audio), GIVE_UP_SECONDS)


def _tell(room_id, message_id, problem) -> None:
    room, members = room_and_members(room_id)
    message = Message.objects.filter(pk=message_id).first()
    if room is None or message is None:
        return
    # Asked of the saved note, since a restart can come between the save and its answer.
    if decrypt_stored(room, message)[0] == VOICE_MESSAGE_PLACEHOLDER:
        Message.objects.filter(pk=message_id).update(voice_transcript=VOICE_TRANSCRIPTION_FAILED_MARKER)
        tasks.announce_transcript(room.id, message_id, VOICE_TRANSCRIPTION_FAILED_MARKER)
    if not is_kazi_chat(members) and strip_wake_word(decrypt_stored(room, message)[0]) is not None:
        return persist_turn_notice(room, problem)  # called by name in a room with more people
    if is_kazi_chat(members):  # people talking to each other did not ask Kazi anything
        persist_turn_notice(room, problem)


def for_kazi(room_id, text) -> str:
    """The words as the room gets them: called by name, Kazi is called."""
    _room, members = room_and_members(room_id)
    if not is_kazi_chat(members):
        text = _CALLED.sub("@kazi ", text).strip()
    return text


def _keep(room_id, message_id, text):
    text = for_kazi(room_id, text)
    room, _members = room_and_members(room_id)
    message = Message.objects.select_related("member__User").get(pk=message_id)
    tasks.keep_transcript(room, message, text)
    return message, text


async def _answered(room_id, user, message, text) -> bool:
    result = await answer_saved_message(room_id, user, message, text)
    return result.code != "server_error" or result.turn_queued


async def _listen(room_id, user, message_id, name, audio) -> None:
    problem = FAILED
    try:
        text = await _heard(name, audio)
        if text:
            message, text = await sync_to_async(_keep)(room_id, message_id, text)
            problem = NOT_ANSWERED
            if len(text) <= MAX_CHARS:
                if await _answered(room_id, user, message, text):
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


def _busy(user) -> bool:
    return _listening[user.id] >= NOTES_AT_ONCE


async def write_down(user, audio) -> tuple:
    """(words, problem) of a recording that its owner checks before sending. Nothing is saved."""
    if _busy(user):
        return "", "Kazi is still listening to your last voice notes. Wait a moment, then try again."
    _listening[user.id] += 1
    # Counted until the ear is done: a person who discards leaves a request behind that is still paid for.
    job, loop = _ears.submit(_hear, "voice.webm", audio), asyncio.get_running_loop()
    job.add_done_callback(lambda _job: loop.call_soon_threadsafe(_listening.subtract, [user.id]))
    try:
        words = await asyncio.wait_for(asyncio.wrap_future(job), GIVE_UP_SECONDS)
        return words, "" if words else "There were no words in it that Kazi could hear."
    except _NotSetUp:
        return "", "Kazi can't listen yet: no OpenAI key is set."
    except Exception as exc:
        # Its text can hold a part of the key.
        logger.error("A recording was not written down: %s", type(exc).__name__)
        return "", "The speech service did not answer."


def answer(room_id, user, message, text) -> None:
    """Answer a note that was saved with the words its sender had checked."""
    async def run():
        try:
            if await _answered(room_id, user, message, text):
                return
        except asyncio.CancelledError:  # a restart
            await sync_to_async(_tell)(room_id, message.id, NOT_ANSWERED)
            raise
        except Exception as exc:
            logger.error("Voice note %s was not answered: %s", message.id, type(exc).__name__)
        await sync_to_async(_tell)(room_id, message.id, NOT_ANSWERED)
    get_turn_runner().run_beside(run())


def _claim(room_id, user, message_id):
    """The sound of a failed note of this person's own, for one listener at a time."""
    room, _members = room_and_members(room_id)
    message = room and room.chats.filter(pk=message_id, is_voice=True, member__User=user).first()
    if not message:
        return "not_authorized", None
    if not cache.add(voice_again_key(message_id), 1, timeout=GIVE_UP_SECONDS + 30):
        return "", None
    try:
        # Asked after the claim: whoever held it before may have written the note down.
        message.refresh_from_db()
        said = voice_fields(message, decrypt_stored(room, message)[0], claimed=True).get("voice_transcript")
        stored = re.search(rf"voice/{room.id}/[0-9a-f]{{32}}(\.[a-z0-9]+)$", (message.audio_url or "").split("?")[0])
        if said != VOICE_TRANSCRIPTION_FAILED_MARKER or not stored:
            _let_go(message_id)
            return "", None
        with default_storage.open(stored[0]) as sound:
            audio = sound.read()
        Message.objects.filter(pk=message_id).update(voice_transcript=VOICE_STATUS_MARKER)
        tasks.announce_transcript(room.id, message_id, VOICE_STATUS_MARKER)
        return "", (f"voice{stored[1]}", audio)
    except Exception:
        _let_go(message_id)
        raise


def _let_go(message_id) -> None:
    try:
        cache.delete(voice_again_key(message_id))
    except Exception as exc:  # it ends by itself
        logger.warning("Voice note %s stays claimed: %s", message_id, type(exc).__name__)


async def listen_again(room_id, user, message_id) -> Optional[str]:
    """Listen once more to a note that failed, with the same recording. Returns why not, if it is refused."""
    if _busy(user):
        return "rate_limited"
    _listening[user.id] += 1  # before the claim, which another tab's try could overtake
    sound = None
    try:
        refusal, sound = await sync_to_async(_claim)(room_id, user, message_id)
    finally:
        if sound is None:
            _listening.subtract([user.id])
    if sound is None:
        return refusal

    async def run():
        try:
            await _listen(room_id, user, message_id, *sound)
        finally:
            await sync_to_async(_let_go)(message_id)
    get_turn_runner().run_beside(run())
    return None
