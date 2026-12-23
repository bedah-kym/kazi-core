"""The sound of a voice note, for a model that can hear (#534).

A turn keeps a marker in place of the sound, so the saved state, the logs and the receipts never hold it.
"""
from __future__ import annotations

import asyncio
import base64
import logging
import re
from typing import Any, Dict, Iterator, List, Optional, Tuple, Union

from asgiref.sync import sync_to_async
from django.conf import settings
from django.core.files.storage import default_storage

from orchestration.llm_openai import VOICE_NOTE_TYPE

from .models import VOICE_STATUS_MARKER, Chatroom

logger = logging.getLogger(__name__)

MAX_BYTES = 10 * 1024 * 1024  # as for an upload
MAX_SECONDS = 5 * 60  # few words can come with a long recording, and every model call pays for its length
READ_SECONDS = 10
MAX_PARTS = 200_000  # of a file; five minutes of WebM have about 15,000
MAX_DEPTH = 8  # of an MP4 file, itself included; a recording has 4

# WebM: the parts that hold the parts we read.
_SEGMENT, _INFO, _CLUSTER, _BLOCK_GROUP = 0x18538067, 0x1549A966, 0x1F43B675, 0xA0
_TIME_SCALE, _CLUSTER_START, _BLOCK, _SIMPLE_BLOCK = 0x2AD7B1, 0xE7, 0xA1, 0xA3


class _WordsOnly(Exception):
    """Why the model gets the words of a note without its sound."""


def spoken(text: str, message_id: Optional[int]) -> Union[str, List[Dict[str, Any]]]:
    """The content of a new user message; that of a voice note has a marker in place of its sound."""
    if not message_id or not settings.VOICE_TO_MODEL:
        return text
    return [{"type": VOICE_NOTE_TYPE, "message_id": message_id}, {"type": "text", "text": text}]


def stored_sound(room_id, audio_url) -> Optional["re.Match"]:
    """A recording of this room by its path in the storage. The address itself is never fetched."""
    return re.search(rf"voice/{room_id}/[0-9a-f]{{32}}(\.[a-z0-9]+)$", (audio_url or "").split("?")[0])


def _number(data: bytes, at: int, is_id: bool) -> Tuple[Optional[int], int]:
    """A WebM number and where it ends. An id keeps the bits that give its length; a size can be unknown (None)."""
    length = 9 - data[at].bit_length()
    if length > 8:
        raise ValueError("not WebM")
    value = int.from_bytes(data[at:at + length], "big")
    if not is_id:
        value -= 1 << (7 * length)
        if value == (1 << (7 * length)) - 1:
            value = None
    return value, at + length


def _webm_seconds(data: bytes) -> float:
    """Until the start of the last block. A browser writes no length in the file."""
    at = parts = start = last = 0
    scale = 1_000_000
    while at < len(data):
        parts += 1
        if parts > MAX_PARTS:
            raise ValueError("too many parts")
        kind, at = _number(data, at, True)
        size, at = _number(data, at, False)
        if kind in (_SEGMENT, _INFO, _CLUSTER, _BLOCK_GROUP):
            continue
        if size is None:
            raise ValueError("a part without an end")
        if kind == _CLUSTER_START:
            start = int.from_bytes(data[at:at + min(size, 8)], "big")
        elif kind == _TIME_SCALE:
            scale = int.from_bytes(data[at:at + min(size, 8)], "big")
        elif kind in (_BLOCK, _SIMPLE_BLOCK):  # one byte for the track, then the time in its cluster
            last = max(last, start + int.from_bytes(data[at + 1:at + 3], "big", signed=True))
        at += size
    return last * scale / 1_000_000_000


def _boxes(data: bytes) -> Iterator[Tuple[bytes, int]]:
    """The boxes of an MP4 file: their kind and where their content starts."""
    at = parts = 0
    ends = [len(data)]  # of the file and of the boxes we are in; no recursion, so depth does not slow a step
    while ends:
        if at + 8 > ends[-1]:
            at = ends.pop()
            continue
        parts += 1
        if parts > MAX_PARTS or len(ends) > MAX_DEPTH:
            raise ValueError("too many parts, or too deep")
        size, kind, head = int.from_bytes(data[at:at + 4], "big"), data[at + 4:at + 8], 8
        if size == 1:
            size, head = int.from_bytes(data[at + 8:at + 16], "big"), 16
        size = size or ends[-1] - at
        if size < head:
            raise ValueError("not MP4")
        if kind in (b"moov", b"trak", b"mdia", b"moof", b"traf"):
            ends.append(min(ends[-1], at + size))
            at += head
        else:
            yield kind, at + head
            at += size


def _mp4_seconds(data: bytes) -> float:
    """The length in the header, or in a file written in pieces its AAC frames of 1,024 samples."""
    scale = length = frames = 0
    for kind, at in _boxes(data):
        if kind == b"mdhd":
            size = 8 if data[at] == 1 else 4
            at += 4 + 2 * size
            scale = int.from_bytes(data[at:at + 4], "big")
            length = int.from_bytes(data[at + 4:at + 4 + size], "big")
        elif kind == b"trun":
            frames += int.from_bytes(data[at + 4:at + 8], "big")
    return max(length, frames * 1024) / scale


def _data_url(path: str) -> str:
    with default_storage.open(path) as sound:
        audio = sound.read(MAX_BYTES + 1)
    if len(audio) > MAX_BYTES:
        raise _WordsOnly("too large")
    if audio[4:8] == b"ftyp":  # Safari's, also under the page's .webm name
        kind, seconds = "mp4", _mp4_seconds(audio)
    elif audio.startswith(b"\x1aE\xdf\xa3"):
        kind, seconds = "webm", _webm_seconds(audio)
    else:
        raise _WordsOnly("neither WebM nor MP4")
    if not 0 < seconds <= MAX_SECONDS:
        raise _WordsOnly("too long, or without a length")
    return f"data:audio/{kind};base64,{base64.b64encode(audio).decode()}"


class TurnSound:
    """The sound behind a turn's marker: read once, when a model that hears is called, and never saved."""

    def __init__(self, room_id, user_id, message_id):
        self.room_id, self.user_id, self.message_id = room_id, user_id, message_id
        self._url: Optional[str] = None
        self._read = False

    @classmethod
    def behind(cls, messages, room_id, user_id) -> Optional["TurnSound"]:
        for message in messages:
            content = message.get("content")
            for block in content if isinstance(content, list) else []:
                if isinstance(block, dict) and block.get("type") == VOICE_NOTE_TYPE:
                    return cls(room_id, user_id, block.get("message_id"))
        return None

    async def load(self) -> Optional[str]:
        """The sound as a data address, or None: then the words have to do."""
        if not self._read:
            self._read = True
            try:
                self._url = await asyncio.wait_for(self._load(), READ_SECONDS)
            except Exception as exc:
                why = str(exc) if isinstance(exc, _WordsOnly) else type(exc).__name__
                logger.info("Voice note %s goes to the model as words only: %s", self.message_id, why)
        return self._url

    def drop(self) -> None:
        """The model refused it, so the rest of the turn goes on without."""
        self._url = None

    async def _load(self) -> str:
        if not settings.VOICE_TO_MODEL:
            raise _WordsOnly("VOICE_TO_MODEL is off")
        path = await sync_to_async(self._path)()
        # Not on the thread that all database work shares: the storage can be another server.
        return await asyncio.to_thread(_data_url, path)

    def _path(self) -> str:
        """Asked again in every run: a paused turn can go on long after the person left or the note was deleted."""
        room = Chatroom.objects.filter(
            pk=self.room_id, participants__User_id=self.user_id, participants__User__is_active=True).first()
        # Words that their sender checked have no such mark. They go alone, so sound and words never disagree.
        note = room and room.chats.filter(
            pk=self.message_id, is_voice=True, member__User_id=self.user_id, voice_transcript=VOICE_STATUS_MARKER).first()
        stored = note and stored_sound(room.id, note.audio_url)
        if not stored:
            raise _WordsOnly("no recording that this person may use")
        return stored[0]
