"""Chat WebSocket consumer.

The v2 frame contract this consumer speaks is ``docs/contracts/turn-stream.md``.
"""
import json
import random
import re
import traceback
from functools import partial
from time import monotonic
from asgiref.sync import sync_to_async
from django.utils import timezone
from channels.generic.websocket import AsyncWebsocketConsumer
from django.core.files.storage import default_storage
from django.core.files.base import ContentFile
from django.contrib.auth import get_user_model
import os
import uuid
from base64 import b64encode, b64decode
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.exceptions import InvalidKey
from users.encryption import TokenEncryption
from users.socket_login import CHECK_FAILED, LoginBoundSocket, really_cancelled
import logging
import asyncio
from .models import Message, Member, Chatroom, RoomReadState
from .turn_runner import deliver_stop_notice
from .stream_protocol import (
    finish_won_ending,
    message_created_frame,
    send_group,
    won_terminal_timeout,
)
from . import presence
from .presence import agent_status
from .transcript import BOT_USERNAME
from django.conf import settings
from django.utils.text import get_valid_filename
logger = logging.getLogger(__name__)
User = get_user_model()

# FU-48: last-seen writes are throttled per member so a busy room's presence
# beats and disconnects cannot each cost a write. The window is wall-clock
# independent; the value is a monotonic stamp.
LAST_SEEN_WRITE_INTERVAL_SECONDS = 60.0
_LAST_SEEN_WRITES: dict = {}

# turn.resume abuse bounds: one resume per turn per socket, and a few a minute.
RESUME_RATE_LIMIT = 5
RESUME_RATE_WINDOW_SECONDS = 60.0


def _reset_last_seen_throttle() -> None:
    """Clear the per-process throttle (tests only)."""
    _LAST_SEEN_WRITES.clear()


# Per-(room, user) turns are serialised by the database queue in
# ``turn_runner``: a second message is saved as a queued Turn and the running
# owner drains it. No in-process lock is involved (#216b-2).


DECRYPT_FAILED = "Error: Could not decrypt message."

# The only text a v2 ``error`` frame carries: fixed per code, never an
# exception's text and never client input.
V2_ERROR_MESSAGES = {
    "cancel_denied": "That turn cannot be cancelled.",
    "turn_ended": "That turn has already ended.",
    "server_error": "Something went wrong on our side. Please try again.",
    "resume_denied": "That turn cannot be resumed.",
    "resume_unavailable": "That turn can't be replayed. Reload the messages.",
    "resume_limited": "Too many resume requests.",
    "unknown_command": "That command is not supported.",
    "fetch_failed": "Messages could not be loaded.",
    "invalid_sender": "The sender does not match this connection.",
    "user_not_found": "Your account could not be found.",
    "invalid_room": "That room does not match this connection.",
    "room_not_found": "This room could not be found.",
    "muted": "You are muted in this room.",
    "rate_limited": "Too many requests. Please wait a moment.",
    "not_member": "You are not a member of this room.",
    "not_authorized": "You are not authorized for this chat.",
    "invalid_content": "The message is empty or too long.",
    "encryption_failed": "The message could not be secured, so it was not sent.",
    "invalid_file": "The file could not be read.",
    "unsupported_file_type": "That file type is not supported.",
    "file_too_large": "That file is too large. The limit is 5 MB.",
    "invalid_audio": "The audio could not be read.",
    "audio_too_large": "That audio is too large. The limit is 10 MB.",
}


CLIENT_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")


def _client_id(data):
    """The id the page made for its message, so an answer can name it. Anything else is as if there were none."""
    value = data.get("client_id")
    return value if isinstance(value, str) and CLIENT_ID_RE.fullmatch(value) else None


def _v2_error_frame(code, turn_id=None, about=None) -> dict:
    if code not in V2_ERROR_MESSAGES:
        logger.warning("Unknown v2 error code %r was sent as server_error", code)
        code = "server_error"
    frame = {"v": 2, "type": "error", "code": code, "message": V2_ERROR_MESSAGES[code]}
    if turn_id:
        frame["turn_id"] = str(turn_id)
    return {**frame, **(about or {})}


def _resync_state(turn_id):
    """The turn row snapshot for ``turn.resync`` and replay completeness."""
    from orchestration.models import Turn
    from orchestration.turns import TERMINAL_STATES, _saved_reply_message_id

    row = Turn.objects.filter(pk=turn_id).values(
        "state", "stream_seq",
    ).first()
    if row is None:
        return None
    state = row["state"]
    stream_seq = int(row["stream_seq"] or 0)
    if state in TERMINAL_STATES:
        if state in ("cancelled", "superseded", "expired"):
            return "ended", None, stream_seq
        return "ended", _saved_reply_message_id(turn_id), stream_seq
    if state == "paused":
        return "paused", None, stream_seq
    return "running", None, stream_seq


async def _read_active_part(turn_id):
    """Read the open part off the ORM thread within the buffer append bound."""
    from orchestration.turn_buffer import (
        BUFFER_APPEND_TIMEOUT_SECONDS,
        get_active_part,
    )

    try:
        return await asyncio.wait_for(
            asyncio.to_thread(get_active_part, turn_id),
            timeout=BUFFER_APPEND_TIMEOUT_SECONDS,
        )
    except Exception:
        return None


def _replay_reaches_tail(frames, last_seq, state, stream_seq):
    from orchestration.stream_seq import TERMINAL_TYPES

    ended_without_terminal = state == "ended" and not any(
        frame.get("type") in TERMINAL_TYPES for frame in frames
    )
    reached = int(frames[-1].get("seq", -1)) if frames else int(last_seq)
    return not ended_without_terminal and reached >= int(stream_seq)


# Interim: a turn's own save still reaches v2 as ``ai_message_saved`` (its
# terminal names it), and keeps ``command`` beside ``type`` because existing v2
# tests read ``command``. Out-of-turn saves are ``message.created`` (217a-2b-2).
_V2_KEEPS_COMMAND = frozenset({"ai_message_saved"})


def _v2_frame(payload, code=None, about=None) -> dict:
    """The one place a v1-shaped frame becomes a v2 frame.

    A refusal passes its ``code`` and becomes an ``error``; a frame with a
    ``command`` becomes ``{v: 2, type: <command>, ...}``. A frame with neither
    is a bug and fails closed as ``server_error``.
    """
    if code is not None:
        return _v2_error_frame(code, about=about)
    command = payload.get("command")
    if not command:
        logger.warning("An untyped frame was turned into server_error for a v2 socket")
        return _v2_error_frame("server_error")
    frame = {"v": 2, "type": command}
    frame.update(
        (key, value) for key, value in payload.items()
        if key not in ("command", "v", "type")
    )
    if command in _V2_KEEPS_COMMAND:
        frame["command"] = command
    return frame


_MARKDOWN_SPECIAL_RE = re.compile(r'([\\`*_{}\[\]()#+\-.!|~<>&])')


def _escape_markdown_text(text) -> str:
    return _MARKDOWN_SPECIAL_RE.sub(r'\\\1', str(text))


def _markdown_destination(url) -> str:
    return (
        str(url)
        .replace('\\', '\\\\')
        .replace('<', '\\<')
        .replace('>', '\\>')
        .replace('\r', '%0D')
        .replace('\n', '%0A')
    )


def _markdown_file_link(url, name) -> str:
    return f'[{_escape_markdown_text(name)}](<{_markdown_destination(url)}>)'


def _markdown_image(url, alt) -> str:
    return f'![{_escape_markdown_text(alt)}](<{_markdown_destination(url)}>)'


class ChatConsumer(LoginBoundSocket, AsyncWebsocketConsumer):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.aes_gcm = None
        self._access_unknown = False
        # turn.resume state: the room row read at connect (no key read at
        # resume), the turns this socket already replayed, and their times.
        self._room_row = None
        self._resumed_turns: dict = {}
        self._resume_times: list = []

    async def connect(self):
        # 1. Auth check
        if not self.scope["user"].is_authenticated:
            await self.refuse_signed_out()
            return

        # 2. Room setup
        self.room_name = self.scope["url_route"]["kwargs"]["room_name"]
        self.room_group_name = f"chat_{self.room_name}"

        # 3. Check room membership
        current_chat = await self.get_chatroom_for_user(self.room_name, self.scope["user"])
        if not current_chat:
            await self.refuse(4003)
            return
        # The row the handshake already loaded; turn.resume decrypts with its
        # key, so a replay pays no extra room read.
        self._room_row = current_chat
        self._canonical_room_id = current_chat.id
        self.room_group_name = f"chat_{self._canonical_room_id}"

        # 4. Secure session init
        initialized = await self.initialize_secure_session(self.room_name)
        if not initialized:
            await self.close(code=4002)
            return

        # 5. Negotiate the stream protocol BEFORE joining the group or the
        # presence store: a refused handshake must leave no membership behind.
        self._v2_enabled = bool(getattr(settings, "KAZI_STREAM_V2", True))
        offered = list(self.scope.get("subprotocols") or [])
        self.stream_protocol = 1
        chosen_subprotocol = None
        for candidate in offered:
            if candidate == "kazi.v2" and self._v2_enabled:
                self.stream_protocol = 2
                chosen_subprotocol = "kazi.v2"
                break
            if candidate == "kazi.v1":
                self.stream_protocol = 1
                chosen_subprotocol = "kazi.v1"
                break
        self._ready_sent = False
        if chosen_subprotocol is None and any(
            candidate.startswith("kazi.") for candidate in offered
        ):
            # The client offered an unsupported subprotocol only. Answering
            # with none would fail the browser handshake too, so refuse it
            # honestly: close before accept, count it, send no frame, and never
            # join the group or the presence store.
            try:
                from orchestration.telemetry import record_event

                record_event("stream_subprotocol_refused", {
                    "offered": offered[:10],
                    "room_id": self.room_name,
                })
            except Exception:
                logger.debug("Subprotocol refusal not recorded")
            await self.close(code=4004)
            return

        # 6. Join group FIRST. A channel-layer outage must not kill the
        # handshake — the socket stays up degraded (direct sends still work,
        # group events are dropped until Redis recovers).
        try:
            await self.channel_layer.group_add(self.room_group_name, self.channel_name)
        except Exception as exc:
            logger.warning("Channel layer unavailable on connect (%s); joining room degraded", exc)

        if self.stream_protocol == 2:
            await self._join_v2_group()

        room_id = getattr(current_chat, "id", None)
        user_id = self.scope["user"].id
        connection_id = uuid.uuid4().hex[:12]
        self._presence_room_id = room_id
        self._presence_user_id = user_id
        self._presence_connection_id = connection_id

        first_connection = False
        online_ids: set = set()
        if room_id is not None:
            first_connection, online_ids = await presence.connect(
                room_id, user_id, connection_id,
            )
        self._presence_ids = set(online_ids)

        # 7. Accept connection with the negotiated subprotocol.
        if chosen_subprotocol is not None:
            await self.accept(subprotocol=chosen_subprotocol)
            await self._send_session_ready()
        else:
            await self.accept()

        # 7. Announce online once, on the user's first connection.
        if first_connection:
            await self._broadcast_presence("online", timezone.now().isoformat())

        # 8. Send the current snapshot (one store read for the whole room).
        entries = []
        try:
            participants = await self.get_chatroom_participants(current_chat)
            entries = await self._build_presence(participants, online_ids, user_id)
        except Exception as e:
            logger.error(f"Error building presence snapshot: {e}")
            logger.error(traceback.format_exc())

        logger.info(f"Sending presence snapshot to {self.scope['user'].username}: {len(entries)} users")
        await self.send_message({
            "command": "presence_snapshot",
            "presence": entries,
        })

        # 9. Keep this connection's member fresh until it closes.
        if room_id is not None:
            self._presence_task = asyncio.create_task(
                self._presence_loop(room_id, user_id, connection_id)
            )

    async def _broadcast_presence(self, status, last_seen):
        """Broadcast a human's presence change to the room (best effort)."""
        try:
            await asyncio.wait_for(
                self.channel_layer.group_send(
                    self.room_group_name,
                    {
                        "type": "presence_update",
                        "user": self.scope["user"].username,
                        "status": status,
                        "last_seen": last_seen,
                        "kind": "human",
                    },
                ),
                timeout=2.0,
            )
        except Exception as exc:
            logger.warning("Presence broadcast skipped (%s); room sees stale presence", exc)

    async def _build_presence(self, participants, online_ids, connecting_user_id):
        """One entry per participant, from the room's online ids and the agent's status."""
        entries = []
        for member in participants:
            try:
                uname, uid = await sync_to_async(
                    lambda m: (m.User.username, m.User.id)
                )(member)
            except Exception as e:
                logger.error(f"Could not get username from member: {e}")
                continue

            # The bot has no socket, so its status is declared, not inferred.
            if uname == BOT_USERNAME:
                entries.append({
                    "user": uname,
                    "status": agent_status(),
                    "last_seen": None,
                    "kind": "agent",
                })
                continue

            is_online = uid in online_ids or uid == connecting_user_id
            last_seen = None
            if not is_online:
                member_last_seen = getattr(member, "last_seen", None)
                if member_last_seen is not None:
                    try:
                        last_seen = member_last_seen.isoformat()
                    except Exception:
                        last_seen = None
            entries.append({
                "user": uname,
                "status": "online" if is_online else "offline",
                "last_seen": last_seen,
                "kind": "human",
            })
        return entries

    async def _save_member_last_seen(self, user_id, *, force: bool = False):
        """Save "now" as the member's last seen time and return it.

        Presence ticks are throttled to one write per member per minute
        (FU-48). The final disconnect passes ``force=True`` so the last value
        is always stored; it also drops the throttle entry so the map cannot
        grow without bound. A skipped save still returns the current time so
        the caller's broadcast stays honest.
        """
        now = timezone.now()
        stamp = monotonic()
        if not force:
            last = _LAST_SEEN_WRITES.get(user_id)
            if last is not None and stamp - last < LAST_SEEN_WRITE_INTERVAL_SECONDS:
                return now

        def _save():
            Member.objects.filter(User_id=user_id).update(last_seen=now)

        try:
            await sync_to_async(_save)()
        except Exception as exc:
            # A failed write must not consume the window: retry next time.
            logger.debug("Member.last_seen save skipped: %s", exc)
            return now
        if force:
            _LAST_SEEN_WRITES.pop(user_id, None)
        else:
            _LAST_SEEN_WRITES[user_id] = stamp
        return now

    async def _presence_loop(self, room_id, user_id, connection_id):
        # A random first sleep spreads connections restored by a deploy.
        await asyncio.sleep(
            random.uniform(0, presence.beat_interval_seconds())  # nosec B311 — deploy jitter, not a security decision
        )
        while True:
            keep_going = True
            try:
                keep_going = await self._presence_tick(room_id, user_id, connection_id)
            except (Exception, asyncio.CancelledError) as exc:
                # Only a real cancel ends the beat: without it nothing checks the login or the room.
                if really_cancelled(exc):
                    raise
                logger.warning("Presence tick skipped: %r", exc)
            if keep_going is False:
                return
            await asyncio.sleep(presence.beat_interval_seconds())

    async def _presence_tick(self, room_id, user_id, connection_id):
        # The login comes first: without one, nothing below may run.
        if await self.close_if_login_ended():
            return False
        # Membership is re-checked before anything it guards: a removed member must
        # not keep receiving, and a check that errors denies. This sits outside
        # the presence-store catch-all below on purpose.
        if not await self._membership_allows(room_id, user_id):
            await self._close_removed(from_beat=True)
            return False
        # Re-add every beat: it heals a join that failed at connect and refreshes
        # the group expiry, so a long-lived socket keeps receiving.
        await self._rejoin_room_groups()

        # A store hiccup must not close the socket; the loop keeps going.
        try:
            online_ids = await presence.beat(room_id, user_id, connection_id)
            # None: the store could not be read. Keep what the page last showed
            # rather than turning the whole room offline.
            if online_ids is not None and online_ids != getattr(self, "_presence_ids", set()):
                chat = await self.get_current_chatroom(room_id)
                if chat is not None:
                    participants = await self.get_chatroom_participants(chat)
                    entries = await self._build_presence(participants, online_ids, user_id)
                    await self.send_message({
                        "command": "presence_snapshot",
                        "presence": entries,
                    })
                    self._presence_ids = set(online_ids)
            self._presence_ticks = getattr(self, "_presence_ticks", 0) + 1
            if self._presence_ticks % 10 == 0:
                await self._save_member_last_seen(user_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Presence tick skipped: %s", exc)
        return True

    async def _rejoin_room_groups(self) -> None:
        """Heal a degraded join and refresh both groups' expiry (G17)."""
        try:
            await asyncio.wait_for(
                self.channel_layer.group_add(self.room_group_name, self.channel_name),
                timeout=2.0,
            )
        except Exception as exc:
            # Degraded, not fatal: retried next beat.
            logger.warning("Room group re-join failed for %s (%s)", self.channel_name, exc)
        if getattr(self, "stream_protocol", 1) == 2:
            await self._join_v2_group()

    async def _membership_allows(self, room_id=None, user_id=None) -> bool:
        """Whether this socket's user still belongs to the room; an error denies.

        ``_access_unknown`` says the cache was down, so the socket closes with a
        code the client may retry instead of "you were removed".
        """
        self._access_unknown = False
        if room_id is None:
            room_id = getattr(
                self, "_canonical_room_id", getattr(self, "room_name", None),
            )
        user_id = self.scope["user"].id if user_id is None else user_id
        from orchestration.security_policy import (
            room_access_is_unknown,
            user_has_room_access,
        )

        try:
            allowed = bool(await user_has_room_access(user_id, room_id))
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning(
                "Room membership check failed; closing the socket", exc_info=True,
            )
            return False
        if not allowed:
            self._access_unknown = room_access_is_unknown()
            return False
        return await self._user_is_active(user_id)

    async def _user_is_active(self, user_id) -> bool:
        """The cached active flag, backed by one query on a cold cache."""
        from chatbot.access_cache import (
            CACHE_ERRORS,
            read_active,
            remember_active_if_absent,
            remember_inactive,
        )

        def _check():
            cached = read_active(user_id)
            if cached is not None:
                return cached
            active = User.objects.filter(id=user_id, is_active=True).exists()
            if active:
                remember_active_if_absent(user_id)
                # A marker stored since the DB read wins (a racing deactivation
                # leaves 0). None means the cache dropped the write: the DB stands.
                winner = read_active(user_id)
                if winner is not None:
                    return winner
            else:
                remember_inactive(user_id)
            return bool(active)

        try:
            return await sync_to_async(_check)()
        except asyncio.CancelledError:
            raise
        except CACHE_ERRORS as exc:
            logger.warning("User active check stopped: the cache is down (%s)", type(exc).__name__)
            self._access_unknown = True
            return False
        except Exception:
            logger.warning("User active check failed; closing the socket", exc_info=True)
            return False

    async def _leave_room_groups(self) -> None:
        try:
            await asyncio.wait_for(
                self.channel_layer.group_discard(
                    self.room_group_name, self.channel_name,
                ),
                timeout=2.0,
            )
        except Exception as exc:
            logger.warning(
                "Room group discard failed for %s (%s)", self.channel_name, exc,
            )
        await self._leave_v2_group()

    async def leave_groups(self) -> None:
        await self._leave_room_groups()

    async def _close_removed(self, *, from_beat: bool = False) -> None:
        """Leave both room groups and close; the beat task stops itself.

        4003 is final for the client. A check the cache could not answer closes
        with 1011 instead: the client reconnects and the handshake decides.
        """
        code = CHECK_FAILED if self._access_unknown else 4003
        if getattr(self, "_membership_closed", False) or self._login_over:
            return
        self._membership_closed = True
        if not from_beat:
            await self._stop_presence()
        await self._leave_room_groups()
        await self.close(code=code)

    async def membership_revoked(self, event):
        """A named removal closes only those users' sockets in this room."""
        if self.scope["user"].id in (event.get("user_ids") or []):
            self._access_unknown = False
            await self._close_removed()

    async def membership_recheck(self, event):
        """An unnamed removal makes every socket in the room re-check at once."""
        if not await self._membership_allows():
            await self._close_removed()

    async def _stop_presence(self):
        task = getattr(self, "_presence_task", None)
        self._presence_task = None
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:
                pass

    async def __call__(self, scope, receive, send):
        # A beat made with create_task is not cancelled with the consumer and
        # `disconnect` does not run in every teardown, so stop it here too.
        try:
            await super().__call__(scope, receive, send)
        finally:
            task = getattr(self, "_presence_task", None)
            self._presence_task = None
            if task is not None:
                task.cancel()

    async def presence_update(self, event):
        logger.debug(f"presence_update received by {self.scope['user'].username}: {event}")

        payload = {
            "command": "presence",
            "user": event.get("user"),
            "status": event.get("status"),
            "kind": event.get("kind", "human"),
        }

        if 'last_seen' in event:
            payload['last_seen'] = event.get('last_seen')

        logger.debug(f"Sending presence update to client: {payload}")
        await self.send_message(payload)

    @sync_to_async
    def get_chatroom_key(self, room_id):
        """Fetches the Chatroom and its encryption key from the database."""
        try:
            chatroom = Chatroom.objects.get(id=room_id)
            key = chatroom.encryption_key
            if key and key.startswith("enc:"):
                key = TokenEncryption.safe_decrypt(key[4:], default=None)
            return key
        except Chatroom.DoesNotExist:
            logger.error(f"Chatroom with id {room_id} not found.")
            return None

    async def initialize_secure_session(self, room_id):
        """Initialize encryption using the chatroom's shared key."""
        encoded_key = await self.get_chatroom_key(room_id)

        if not encoded_key:
            return False

        try:
            session_key = b64decode(encoded_key.encode('utf-8'))
            self.aes_gcm = AESGCM(session_key)
            return True
        except Exception as e:
            logger.error(f"Failed to create AESGCM instance from key: {e}")
            return False

    async def encrypt_message(self, message_data):
        """Encrypt message data with proper base64 handling"""
        try:
            # Generate proper length nonce (12 bytes is recommended for GCM)
            nonce = os.urandom(12)
            message_bytes = json.dumps(message_data).encode('utf-8')

            # Offload CPU-intensive encryption to thread
            encrypted_data = await sync_to_async(self.aes_gcm.encrypt)(
                nonce,
                message_bytes,
                None
            )

            # Ensure proper base64 encoding with padding
            def encode_base64(data):
                return b64encode(data).decode('utf-8').rstrip('=') + '=' * (-len(data) % 4)

            return {
                'data': encode_base64(encrypted_data),
                'nonce': encode_base64(nonce)
            }
        except Exception as e:
            logger.error(f"Encryption error: {str(e)}")
            return None

    async def decrypt_message(self, encrypted_data, nonce):
        """Decrypt message data with improved base64 and nonce handling"""
        try:
            # Normalize and validate base64 input
            def normalize_base64(s):
                if not isinstance(s, str):
                    return None
                # Remove whitespace and normalize padding
                s = s.strip().replace(' ', '+')
                # Add padding if needed
                padding = 4 - (len(s) % 4)
                if padding < 4:
                    s += '=' * padding
                return s

            # Normalize inputs
            encrypted_data = normalize_base64(encrypted_data)
            nonce = normalize_base64(nonce)

            if not encrypted_data or not nonce:
                logger.error("Invalid base64 input")
                return None

            try:
                encrypted_bytes = b64decode(encrypted_data)
                nonce_bytes = b64decode(nonce)

                # Validate nonce length
                if not (8 <= len(nonce_bytes) <= 128):
                    logger.error(f"Invalid nonce length: {len(nonce_bytes)}")
                    return None

                # Offload CPU-intensive decryption to thread
                decrypted_data = await sync_to_async(self.aes_gcm.decrypt)(
                    nonce_bytes,
                    encrypted_bytes,
                    None
                )
                return json.loads(decrypted_data.decode('utf-8'))
            except InvalidKey:
                logger.error("Decryption failed: Invalid key or MAC.")
                return None
            except Exception as e:
                logger.error(f"Decryption operation failed: {str(e)}")
                return None

        except Exception as e:
            logger.error(f"General decryption error: {str(e)}")
            return None

    def _decode_base64_payload(self, payload):
        if not isinstance(payload, str):
            raise ValueError("Invalid payload")
        if ';base64,' in payload:
            payload = payload.split(';base64,', 1)[1]
        payload = payload.strip().replace(' ', '+')
        return b64decode(payload)

    async def disconnect(self, close_code):
        if not hasattr(self, 'room_group_name'):
            # Connection was never fully established
            return

        # Stop this connection's beat first so it cannot re-add the member.
        await self._stop_presence()

        try:
            await self._leave_v2_group()

            # 1. Leave the chat group with timeout
            try:
                await asyncio.wait_for(
                    self.channel_layer.group_discard(self.room_group_name, self.channel_name),
                    timeout=2.0
                )
            except asyncio.TimeoutError:
                logger.warning(f"Group discard timed out for {self.channel_name}")

            # 2. The user is offline only when this was their last connection.
            room_id = getattr(self, "_presence_room_id", None)
            user_id = getattr(self, "_presence_user_id", None)
            connection_id = getattr(self, "_presence_connection_id", None)
            if room_id is not None and connection_id is not None:
                last = await presence.disconnect(room_id, user_id, connection_id)
                if last:
                    seen_at = await self._save_member_last_seen(
                        user_id, force=True,
                    )
                    await self._broadcast_presence("offline", seen_at.isoformat())

        except Exception as e:
            logger.error(f"Disconnect error for {self.channel_name}: {e}")

    async def _send_session_ready(self) -> None:
        """Answer the socket's protocol negotiation once (contract)."""
        if getattr(self, "_ready_sent", False):
            return
        self._ready_sent = True
        await self.send(text_data=json.dumps({
            "v": 2,
            "type": "session.ready",
            "protocol": self.stream_protocol,
            "resumable": self.stream_protocol == 2,
        }))

    async def _send_v2_error(self, code: str, turn_id=None) -> None:
        """A fixed-text refusal; it never repeats client input."""
        await self.send(text_data=json.dumps(_v2_error_frame(code, turn_id)))

    async def _handle_hello(self, data) -> None:
        """Choose v2 when the client prefers it; a second hello is ignored."""
        if getattr(self, "_ready_sent", False):
            return
        protocols = data.get("protocols")
        if not isinstance(protocols, list):
            # A malformed offer is v1, never a crash.
            protocols = [1]
        protocols = protocols[:10]
        # ``protocols`` is an ordered preference: take the first entry the
        # server supports. v1 is always supported; v2 only when enabled.
        self.stream_protocol = 1
        for candidate in protocols:
            if candidate == 2 and self._v2_enabled:
                self.stream_protocol = 2
                break
            if candidate == 1:
                self.stream_protocol = 1
                break
        if self.stream_protocol == 2:
            await self._join_v2_group()
        await self._send_session_ready()

    @property
    def v2_group_name(self) -> str:
        return f"{self.room_group_name}_v2"

    async def _join_v2_group(self) -> None:
        """Join the room's v2-only group, which carries frames a v1 socket must never queue."""
        self._v2_join_attempted = True
        try:
            await asyncio.wait_for(
                self.channel_layer.group_add(self.v2_group_name, self.channel_name),
                timeout=2.0,
            )
            self._in_v2_group = True
        except Exception as exc:
            logger.warning("Channel layer unavailable for the v2 group (%s)", exc)
            # A timed-out add may still have landed: undo it, so the socket is
            # either in the group (and echoed through it) or not in it at all.
            await self._discard_v2_group()

    async def _discard_v2_group(self) -> None:
        try:
            await asyncio.wait_for(
                self.channel_layer.group_discard(self.v2_group_name, self.channel_name),
                timeout=2.0,
            )
        except Exception as exc:
            logger.warning("V2 group discard failed for %s (%s)", self.channel_name, exc)

    async def _leave_v2_group(self) -> None:
        if getattr(self, "_v2_join_attempted", False):
            await self._discard_v2_group()

    async def _handle_turn_cancel(self, data) -> None:
        """Refuse or run a turn.cancel exactly as the contract states.

        The room check and the owner check run before the already-ended check,
        so a refusal never reveals whether a turn exists; a lookup error denies.
        A v1 socket has no typed frames, so the command is ignored there.
        """
        from orchestration.turns import TERMINAL_STATES

        if getattr(self, "stream_protocol", 1) != 2:
            return
        raw_turn_id = data.get("turn_id")
        try:
            turn_id = str(uuid.UUID(str(raw_turn_id)))
        except (ValueError, TypeError, AttributeError):
            # A malformed id is refused exactly like a foreign one, and it is
            # never echoed back.
            await self._send_v2_error("cancel_denied")
            return
        room_id = getattr(
            self, "_canonical_room_id", getattr(self, "room_name", None),
        )
        user_id = self.scope["user"].id

        def _lookup():
            from orchestration.models import Turn

            return (
                Turn.objects.filter(pk=turn_id)
                .values("room_id", "user_id", "state", "version")
                .first()
            )

        try:
            row = await sync_to_async(_lookup)()
        except Exception:
            row = None
        if row is None:
            await self._send_v2_error("cancel_denied", turn_id)
            return
        if (
            str(row["room_id"]) != str(room_id)
            or row["user_id"] != user_id
        ):
            await self._send_v2_error("cancel_denied", turn_id)
            return
        if row["state"] in TERMINAL_STATES:
            await self._send_v2_error("turn_ended", turn_id)
            return

        state = row["state"]
        if state in ("running", "committing"):
            from .turn_runner import _stop_active_turn

            # The exact stop path: flag the running turn, cancel the owner's
            # queued turns, and keep the notice the typed stop saves.
            notice = await _stop_active_turn(
                room_id, user_id, username=self.scope["user"].username,
            )
            if notice:
                await deliver_stop_notice(room_id, notice)
            return
        if state == "paused":
            from orchestration.agent_loop import (
                cancel_pending_action,
                load_pending_state,
            )
            from orchestration.stream_seq import emit_terminal
            from orchestration.tool_calls import (
                did_not_run_reason,
                record_tool_calls,
            )
            from orchestration.turns import (
                approval_short_id_for_turn,
                approval_short_id_from_state,
                atransition,
                get_paused_turn,
            )

            paused = await sync_to_async(get_paused_turn)(room_id, user_id)
            held_state = await load_pending_state(room_id, user_id)
            # The approval id must be read before the paused->cancelled CAS
            # clears the encrypted state. A budget or quota pause has none.
            approval_id = ""
            if (
                paused is not None
                and getattr(paused, "pause_kind", None) == "approval"
            ):
                approval_id = approval_short_id_from_state(held_state)
                if not approval_id:
                    # The deadline passed between the loader's lazy-expiry check
                    # and its own guard, so it returned None while the row is
                    # still paused and this CAS can win. Read the captured row.
                    approval_id = await sync_to_async(
                        approval_short_id_for_turn,
                    )(paused)
            before = []
            if approval_id:
                before = [{
                    "type": "approval.resolved",
                    "approval_id": approval_id,
                    "decision": "cancelled",
                    "by": self.scope["user"].username,
                }]
            won = await atransition(
                turn_id, row["version"], "cancelled",
                from_state="paused", end_reason="cancelled",
            )
            if not won:
                # A loser changes nothing about the pause: a "yes" may now own
                # the approval and its loop state.
                return
            # This writer won, so it resolves the approval row and loop state.
            held = list(
                getattr(held_state, "pending_tools", None)
                or (
                    [held_state.pending_tool]
                    if held_state and held_state.pending_tool else []
                )
            )
            iteration = int(getattr(held_state, "iteration", 0) or 0)

            def _record_declined():
                from chatbot.models import Chatroom

                room = Chatroom.objects.filter(pk=room_id).first()
                if room is None:
                    return
                records = [
                    {
                        "call_id": call.get("id"),
                        "name": call.get("name"),
                        "input": call.get("input") or {},
                        "result": {
                            "status": "declined", "message": "you declined",
                        },
                        "shown": did_not_run_reason("declined"),
                        "iteration": iteration,
                        "provenance": "main",
                        "not_run": True,
                    }
                    for call in held if isinstance(call, dict)
                ]
                if not records:
                    return
                record_tool_calls(str(turn_id), room, records)

            async def _cleanup_declined() -> None:
                try:
                    await cancel_pending_action(room_id, user_id)
                except Exception:
                    logger.warning(
                        "Cancelled pause cleanup failed", exc_info=True,
                    )
                if held and paused is not None:
                    try:
                        await sync_to_async(_record_declined)()
                    except Exception:
                        # A failed cleanup must never skip the terminal a won
                        # CAS earned.
                        logger.warning(
                            "Declined call rows not recorded", exc_info=True,
                        )

            await finish_won_ending(
                _cleanup_declined,
                lambda: sync_to_async(emit_terminal)(
                    turn_id, room_id, "turn.cancelled", before=before,
                    room=self._room_row,
                    reason="cancelled", partial=False,
                ),
                timeout=won_terminal_timeout(),
            )
            return
        if state == "queued":
            from orchestration.stream_seq import (
                broadcast_terminal,
                build_terminal_frame,
            )
            from orchestration.turns import transition

            won = await sync_to_async(transition)(
                turn_id, row["version"], "cancelled",
                from_state="queued", end_reason="user_cancel",
            )
            if won:
                # A queued turn ends before it runs: only its terminal, at
                # seq 0, and no increment write (like the key-wide stop).
                await sync_to_async(broadcast_terminal)(
                    room_id,
                    build_terminal_frame(
                        turn_id, "turn.cancelled", 0,
                        reason="user_cancel", partial=False,
                    ),
                    room=self._room_row,
                )
            return
        # Any other resting state has already ended for this command's purpose.
        await self._send_v2_error("turn_ended", turn_id)

    def _resume_rate_allows(self) -> bool:
        """Count every well-formed resume before any turn lookup."""
        now = monotonic()
        self._resume_times = [
            at for at in self._resume_times
            if now - at < RESUME_RATE_WINDOW_SECONDS
        ]
        self._resumed_turns = {
            tid: at for tid, at in self._resumed_turns.items()
            if now - at < RESUME_RATE_WINDOW_SECONDS
        }
        if len(self._resume_times) >= RESUME_RATE_LIMIT:
            return False
        self._resume_times.append(now)
        return True

    def _resume_turn_allows(self, turn_id: str) -> bool:
        """One resume per turn per socket; the window resets it after 60 s."""
        if turn_id in self._resumed_turns:
            return False
        self._resumed_turns[turn_id] = monotonic()
        return True

    async def _handle_turn_resume(self, data) -> None:
        """Answer ``turn.resume`` with a whole replay or one error (217a-3-1).

        The contract's order: a malformed command is refused, the per-minute
        window is charged, then the turn's room is checked against this
        socket's room (a miss is indistinguishable from a turn that does not
        exist), then current membership (a miss or an error closes 4003), then
        the one-per-turn rule. Nothing is replayed from a buffer that is
        missing, expired, broken, evicted, or holds a frame that will not
        decrypt.
        """
        if getattr(self, "stream_protocol", 1) != 2:
            return
        raw_turn_id = data.get("turn_id")
        last_seq = data.get("last_seq")
        if (
            not isinstance(raw_turn_id, str)
            or isinstance(last_seq, bool)
            or not isinstance(last_seq, int)
            or last_seq < 0
        ):
            await self._send_v2_error("resume_denied")
            return
        try:
            turn_id = str(uuid.UUID(raw_turn_id))
        except (ValueError, TypeError, AttributeError):
            await self._send_v2_error("resume_denied")
            return
        if not self._resume_rate_allows():
            await self._send_v2_error("resume_limited", turn_id)
            return
        room_id = (
            self._room_row.pk if getattr(self, "_room_row", None) is not None
            else None
        )

        def _lookup():
            from orchestration.models import Turn

            return Turn.objects.filter(pk=turn_id).values("room_id").first()

        try:
            row = await sync_to_async(_lookup)()
        except Exception:
            row = None
        if row is None or str(row["room_id"]) != str(room_id):
            # The same frame for a foreign and a missing turn: no existence leak.
            await self._send_v2_error("resume_denied")
            return
        if not await self._membership_allows(room_id, self.scope["user"].id):
            await self._close_removed()
            return
        if not self._resume_turn_allows(turn_id):
            await self._send_v2_error("resume_limited", turn_id)
            return
        from orchestration.turn_buffer import get_turn_buffer

        frames = await get_turn_buffer().read(
            turn_id, last_seq, room=self._room_row,
        )
        # The row is read after the buffer, so it is never older than the replay; reading it earlier reopens the short-replay race.
        try:
            resync = await sync_to_async(_resync_state)(turn_id)
        except Exception:
            resync = None
        if resync is None:
            # Both the completeness and resync reads fail closed.
            await self._send_v2_error("resume_unavailable", turn_id)
            return
        state, final_message_id, stream_seq = resync
        if frames is None or not _replay_reaches_tail(
            frames, last_seq, state, stream_seq,
        ):
            active_part = None
            if state == "running":
                active_part = await _read_active_part(turn_id)
            resync_frame = {
                "v": 2,
                "type": "turn.resync",
                "turn_id": str(turn_id),
                "state": state,
                "final_message_id": final_message_id,
                "active_part": active_part,
            }
            await self._send_v2_frames([resync_frame])
            return
        # This socket only; live sends are never paused for a replay.
        await self._send_v2_frames(frames)

    async def receive(self, text_data):
        try:
            data = json.loads(text_data)
            command = data.get("command", None)

            if data.get("type") == "hello":
                await self._handle_hello(data)
                return
            if data.get("type") == "turn.cancel":
                await self._handle_turn_cancel(data)
                return
            if data.get("type") == "turn.resume":
                await self._handle_turn_resume(data)
                return

            if command == 'typing':
                await self.channel_layer.group_send(
                    self.room_group_name,
                    {
                        'type': 'typing_message',
                        'from': data.get('from'),
                    }
                )
                return
            if command == "fetch_messages":
                await self.fetch_messages(data)
            elif command == "new_message":
                await self.new_message(data)
            elif command == "file_message":
                await self.file_message(data)
            elif command == "get_quotas":
                await self.send_quotas()
            elif command == "voice_message":
                await self.voice_message(data)
            elif command == "voice_again":
                await self.voice_again(data)
            else:
                await self.send_message({
                    'member': 'system',
                    'content': f"Unknown command: {command}",
                    'timestamp': str(timezone.now())
                }, code="unknown_command")
        except Exception as e:
            logger.error(f"Error in receive: {str(e)}")
            await self.send_message({
                'member': 'system',
                'content': "An error occurred processing your request",
                'timestamp': str(timezone.now())
            }, code="server_error")

    async def send_quotas(self):
        """Fetch and send user quota stats"""
        try:
            from users.quota_service import QuotaService

            # Use sync_to_async for cache access/calculations if needed
            # (QuotaService mainly uses cache which is often sync in Django, but django-redis can be sync)
            service = QuotaService()
            user_id = self.scope["user"].id

            # Simple wrapper to run it in threadpool if cache backend is blocking
            quotas = await sync_to_async(service.get_user_quotas)(user_id)

            await self.send_message({
                'command': 'user_quotas',
                'quotas': quotas
            })
        except Exception as e:
            logger.error(f"Error sending quotas: {e}")

    async def fetch_messages(self, data):
        try:
            chatid = data['chatid']
            if str(chatid) != str(self.room_name):
                await self.send_chat_message({
                    'member': 'security system',
                    'content': "Invalid room.",
                    'timestamp': str(timezone.now())
                }, code="invalid_room")
                return
            before_id = data.get('before_id')  # None for initial load
            result = await self.get_paginated_messages(chatid, before_id=before_id)
            messages = result['messages']
            # Let message_to_json handle decryption & formatting
            messages_json = [await self.message_to_json(m) for m in messages]
            await self._name_links(messages_json, messages)
            if getattr(self, "stream_protocol", 1) == 2:
                for entry, message in zip(messages_json, messages):
                    entry["turn_id"] = str(message.turn_id) if message.turn_id else None
                from .message_steps import steps_for_history

                steps = await sync_to_async(steps_for_history)(self._room_row, messages, self.scope["user"].id)
                for entry, message in zip(messages_json, messages):
                    if message.id in steps:
                        entry["steps"] = steps[message.id]
            await self.send_message({
                'command': 'messages',
                'messages': messages_json,
                'has_more': result['has_more'],
                'oldest_id': result['oldest_id']
            })
            try:
                await sync_to_async(RoomReadState.objects.update_or_create)(
                    user=self.scope["user"],
                    room_id=chatid,
                    defaults={"last_read_at": timezone.now()},
                )
            except Exception as e:
                logger.warning(f"Read state update skipped: {e}")
        except Exception as e:
            logger.error(f"Error in fetch_messages: {str(e)}")
            await self.send_message({
                'member': 'system',
                'content': 'Error fetching messages',
                'timestamp': str(timezone.now())
            }, code="fetch_failed")

    async def check_rate_limit(self, user_id):
        """Basic rate limiting"""
        RATE_LIMIT = 30  # messages per minute
        current_minute = timezone.now().strftime('%Y-%m-%d-%H-%M')
        cache_key = f"rate_limit:{user_id}:{current_minute}"

        # Using Django's cache framework instead of Redis for simplicity
        from django.core.cache import cache
        current = cache.get(cache_key, 0)
        if current >= RATE_LIMIT:
            return False
        cache.set(cache_key, current + 1, 60)  # Expire after 60 seconds
        return True

    def _terminal_write_timeout(self) -> float:
        return float(getattr(settings, "TURN_SHUTDOWN_GRACE_SECONDS", 20))

    async def _finalize_turn(self, coordinator, result, reply_saved):
        """Finalize the turn, shielding the terminal write from cancellation."""
        timeout = self._terminal_write_timeout()
        task = asyncio.ensure_future(
            coordinator.finalize_turn(result, reply_saved=reply_saved)
        )
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=timeout)
        except asyncio.TimeoutError:
            logger.warning("Turn finalize timed out after saving the reply")
        except asyncio.CancelledError:
            try:
                await asyncio.wait_for(task, timeout=timeout)
            except (Exception, asyncio.TimeoutError):
                logger.warning("Turn finalize after cancellation failed")
            raise
        except Exception:
            logger.warning("Turn finalize after saving the reply failed")

    async def _fail_running_turn(self, result):
        """End a row this consumer still sees running; the reaper's backstop."""
        from orchestration.turn_leases import unregister_live_turn
        from orchestration.turns import atransition

        timeout = self._terminal_write_timeout()
        task = asyncio.ensure_future(atransition(
            result.turn_id, result.turn_version, "failed",
            from_state="running", end_reason="error",
        ))
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=timeout)
        except asyncio.TimeoutError:
            logger.warning("Turn error write timed out; the reaper will end it")
        except asyncio.CancelledError:
            try:
                await asyncio.wait_for(task, timeout=timeout)
            except (Exception, asyncio.TimeoutError):
                logger.warning("Turn error write after cancellation failed")
            raise
        except Exception:
            logger.warning("Turn error write failed; the reaper will end it")
        finally:
            # Whatever the write did, this process no longer holds the turn
            # and must stop renewing it (#216b-1, item 6).
            unregister_live_turn(result.turn_id)

    async def new_message(self, data):
        client_id = _client_id(data)
        about = {"client_id": client_id, "saved": False} if client_id else {}
        try:
            logger.info(
                "=== NEW MESSAGE START === room=%r chars=%s",
                data.get('chatid'), len(str(data.get('message') or '')),
            )

            member_username = data['from']
            if member_username != self.scope["user"].username:
                await self.send_chat_message({
                    'member': 'security system',
                    'content': "Invalid sender.",
                    'timestamp': str(timezone.now())
                }, code="invalid_sender", about=about)
                return

            member_user = self.scope.get("user")
            room_id = data.get('chatid')
            if str(room_id) != str(self.room_name):
                await self.send_chat_message({
                    'member': 'security system',
                    'content': "Invalid room.",
                    'timestamp': str(timezone.now())
                }, code="invalid_room", about=about)
                return

            from .inbound import bind_transport, submit_user_message

            with bind_transport(
                channel_layer=self.channel_layer,
                channel_name=getattr(self, "channel_name", None),
                socket_echo=partial(self._echo_to_socket, client_id=client_id),
            ):
                result = await submit_user_message(
                    self.room_name,
                    member_user,
                    data.get('message', ''),
                    via="web",
                    reply_to=data.get('reply_to'),
                )

            if about:
                about["saved"] = result.committed
            if result.code != "success":
                await self._send_inbound_refusal(result.code, about)
        except Exception as e:
            logger.error("Error in new_message: %s", type(e).__name__)
            logger.error(
                "Full traceback: %s",
                "".join(traceback.format_tb(e.__traceback__)),
            )
            await self.send_chat_message({
                'member': 'security system',
                'content': "Error processing message",
                'timestamp': str(timezone.now())
            }, code="server_error", about=about)

    async def _send_inbound_refusal(self, code, about=None):
        texts = {
            "invalid_sender": "Invalid sender.",
            "user_not_found": "User not found.",
            "invalid_room": "Invalid room.",
            "muted": "You are muted in this room due to multiple flags.",
            "rate_limited": "Rate limit exceeded. Please wait a moment.",
            "not_member": "Not a member of any group.",
            "invalid_content": "Invalid message content.",
            "encryption_failed": "Message encryption failed.",
            "room_not_found": "Chatroom not found.",
            "not_authorized": "Not authorized for this chat.",
            "server_error": "Error processing message",
        }
        if code not in texts:
            code = "server_error"
        message = {
            'member': 'security system',
            'content': texts[code],
            'timestamp': str(timezone.now()),
        }
        if code == "muted":
            await self.send_message(message, code=code, about=about)
        else:
            await self.send_chat_message(message, code=code, about=about)

    async def file_message(self, data):
        try:
            member_username = data['from']
            if member_username != self.scope["user"].username:
                await self.send_chat_message({
                    'member': 'security system',
                    'content': "Invalid sender.",
                    'timestamp': str(timezone.now())
                }, code="invalid_sender")
                return

            get_user = sync_to_async(User.objects.filter(username=member_username).first)
            member_user = await get_user()

            if not member_user:
                await self.send_chat_message({
                    'member': 'security system',
                    'content': "User not found.",
                    'timestamp': str(timezone.now())
                }, code="user_not_found")
                return

            room_id = data.get('chatid')
            if str(room_id) != str(self.room_name):
                await self.send_chat_message({
                    'member': 'security system',
                    'content': "Invalid room.",
                    'timestamp': str(timezone.now())
                }, code="invalid_room")
                return

            # Rate limiting check
            if not await self.check_rate_limit(member_user.id):
                await self.send_chat_message({
                    'member': 'security system',
                    'content': "Rate limit exceeded for file uploads. Please wait.",
                    'timestamp': str(timezone.now())
                }, code="rate_limited")
                return

            # Validate file size and type
            file_data = data.get('file_data', '')
            file_name = data.get('file_name', '')

            if not file_data or not file_name:
                await self.send_chat_message({
                    'member': 'security system',
                    'content': "Invalid file data.",
                    'timestamp': str(timezone.now())
                }, code="invalid_file")
                return

            safe_name = get_valid_filename(file_name)
            _, ext = os.path.splitext(safe_name)
            ext = ext.lower()

            allowed_extensions = {'.txt', '.pdf', '.doc', '.docx', '.jpg', '.jpeg', '.png'}
            if ext not in allowed_extensions:
                await self.send_chat_message({
                    'member': 'security system',
                    'content': "Unsupported file type.",
                    'timestamp': str(timezone.now())
                }, code="unsupported_file_type")
                return

            try:
                file_bytes = self._decode_base64_payload(file_data)
            except Exception:
                await self.send_chat_message({
                    'member': 'security system',
                    'content': "Invalid file encoding.",
                    'timestamp': str(timezone.now())
                }, code="invalid_file")
                return

            if len(file_bytes) > 5 * 1024 * 1024:
                await self.send_chat_message({
                    'member': 'security system',
                    'content': "File too large. Maximum size is 5MB.",
                    'timestamp': str(timezone.now())
                }, code="file_too_large")
                return

            get_member = sync_to_async(Member.objects.filter(User=member_user).first)
            member = await get_member()

            if not member:
                await self.send_chat_message({
                    'member': 'security system',
                    'content': "Not a member of any group.",
                    'timestamp': str(timezone.now())
                }, code="not_member")
                return

            current_chat = await self.get_chatroom_for_user(room_id, member_user)
            if not current_chat:
                await self.send_chat_message({
                    'member': 'security system',
                    'content': "Not authorized for this chat.",
                    'timestamp': str(timezone.now())
                }, code="not_authorized")
                return

            from .inbound import reply_is_in_room

            if not await reply_is_in_room(current_chat.id, data.get('reply_to')):
                logger.warning("Refused a message that answers one outside its room")
                await self._send_inbound_refusal("server_error")
                return

            upload_name = f"chat_uploads/{current_chat.id}/{uuid.uuid4().hex}{ext}"
            file_path = default_storage.save(upload_name, ContentFile(file_bytes))
            file_url = default_storage.url(file_path)

            # Encrypt the file message content
            encrypted_message = await self.encrypt_message({
                'content': _markdown_file_link(file_url, safe_name),
                'timestamp': str(timezone.now())
            })

            if not encrypted_message:
                await self.send_chat_message({
                    'member': 'security system',
                    'content': "Message encryption failed.",
                    'timestamp': str(timezone.now())
                }, code="encryption_failed")
                return

            create_message = sync_to_async(Message.objects.create)
            payload = json.dumps({
                'data': encrypted_message['data'],
                'nonce': encrypted_message['nonce'],
            })
            message = await create_message(
                member=member,
                content=payload,
                timestamp=timezone.now(),
                parent_id=data.get('reply_to')
            )

            await sync_to_async(current_chat.chats.add)(message)
            await sync_to_async(current_chat.save)()

            message_json = await self.message_to_json(message)
            await self._echo_new_message(message, message_json)

            # Notify offline room participants
            try:
                from notifications.services import NotificationService
                await sync_to_async(NotificationService.notify_room_message)(
                    member_user, current_chat, message,
                )
            except Exception as e:
                logger.debug(f"Room notification dispatch skipped: {e}")

        except Exception as e:
            logger.error(f"Error in file_message: {str(e)}")
            await self.send_chat_message({
                'member': 'security system',
                'content': "Error processing file",
                'timestamp': str(timezone.now())
            }, code="server_error")

    async def voice_message(self, data):
        """
        Handle voice note uploads.
        Expects:
        - file_data: Base64 encoded audio
        - text: the words, when the sender checked them first; else Kazi writes the note down
        - file_name: filename (e.g., 'voice_123.webm')
        """
        try:
            member_username = data['from']
            if member_username != self.scope["user"].username:
                await self.send_chat_message({
                    'member': 'security system',
                    'content': "Invalid sender.",
                    'timestamp': str(timezone.now())
                }, code="invalid_sender")
                return

            get_user = sync_to_async(User.objects.filter(username=member_username).first)
            member_user = await get_user()

            if not member_user:
                return

            room_id = data.get('chatid')
            if str(room_id) != str(self.room_name):
                await self.send_chat_message({
                    'member': 'security system',
                    'content': "Invalid room.",
                    'timestamp': str(timezone.now())
                }, code="invalid_room")
                return

            # Rate limit check
            if not await self.check_rate_limit(member_user.id):
                await self.send_chat_message({
                    'member': 'security system',
                    'content': "Rate limit exceeded. Please wait.",
                    'timestamp': str(timezone.now())
                }, code="rate_limited")
                return

            from .inbound import _user_is_muted, reply_is_in_room

            if await sync_to_async(_user_is_muted)(member_user, room_id):
                await self._send_inbound_refusal("muted")
                return

            file_data = data.get('file_data', '')
            file_name = data.get('file_name', '')

            if not file_data or not file_name:
                return

            safe_name = get_valid_filename(file_name)
            _, ext = os.path.splitext(safe_name)
            ext = ext.lower()

            # Validate Audio Extension
            allowed_audio = {'.webm', '.mp3', '.wav', '.m4a', '.ogg'}
            if ext not in allowed_audio:
                await self.send_chat_message({
                    'member': 'security system',
                    'content': "Invalid audio format.",
                    'timestamp': str(timezone.now())
                }, code="invalid_audio")
                return

            try:
                file_bytes = self._decode_base64_payload(file_data)
            except Exception:
                await self.send_chat_message({
                    'member': 'security system',
                    'content': "Invalid audio encoding.",
                    'timestamp': str(timezone.now())
                }, code="invalid_audio")
                return

            if len(file_bytes) > 10 * 1024 * 1024:
                await self.send_chat_message({
                    'member': 'security system',
                    'content': "Audio too large. Maximum size is 10MB.",
                    'timestamp': str(timezone.now())
                }, code="audio_too_large")
                return

            from .voice_notes import MAX_CHARS, answer, for_kazi

            words = data.get("text")
            if words is not None:
                words = words.strip() if isinstance(words, str) else ""
                if not 0 < len(words) <= MAX_CHARS:
                    await self._send_inbound_refusal("invalid_content")
                    return

            get_member = sync_to_async(Member.objects.filter(User=member_user).first)
            member = await get_member()

            if not member:
                return

            current_chat = await self.get_chatroom_for_user(room_id, member_user)
            if not current_chat:
                await self.send_chat_message({
                    'member': 'security system',
                    'content': "Not authorized for this chat.",
                    'timestamp': str(timezone.now())
                }, code="not_authorized")
                return

            if not await reply_is_in_room(current_chat.id, data.get('reply_to')):
                logger.warning("Refused a message that answers one outside its room")
                await self._send_inbound_refusal("server_error")
                return

            file_path = default_storage.save(
                f"voice/{current_chat.id}/{uuid.uuid4().hex}{ext}",
                ContentFile(file_bytes)
            )
            file_url = default_storage.url(file_path)

            if words:
                words = await sync_to_async(for_kazi)(current_chat.id, words)

            # Create Message with is_voice=True
            encrypted_content = await self.encrypt_message({
                'content': words or "[Voice Message]",
                'timestamp': str(timezone.now())
            })

            if not encrypted_content:
                await self.send_chat_message({
                    'member': 'security system',
                    'content': "Message encryption failed.",
                    'timestamp': str(timezone.now())
                }, code="encryption_failed")
                return

            create_message = sync_to_async(Message.objects.create)
            payload = json.dumps({
                'data': encrypted_content['data'],
                'nonce': encrypted_content['nonce']
            })

            message = await create_message(
                member=member,
                content=payload,
                timestamp=timezone.now(),
                parent_id=data.get('reply_to'),
                is_voice=True,
                audio_url=file_url
            )

            await sync_to_async(current_chat.chats.add)(message)
            await sync_to_async(current_chat.save)()

            # Broadcast
            message_json = await self.message_to_json(message)
            message_json['audio_url'] = file_url
            message_json['is_voice'] = True

            await self._echo_new_message(message, message_json)

            if words:
                answer(current_chat.id, member_user, message, words)
            else:
                from .voice_notes import listen

                listen(current_chat.id, member_user, message.id, safe_name, file_bytes)

            # Notify offline room participants
            try:
                from notifications.services import NotificationService
                await sync_to_async(NotificationService.notify_room_message)(
                    member_user, current_chat, message,
                )
            except Exception as e:
                logger.debug(f"Room notification dispatch skipped: {e}")

        except Exception as e:
            logger.error(f"Error in voice_message: {str(e)}")
            await self.send_chat_message({
                'member': 'security system',
                'content': "Error processing voice message",
                'timestamp': str(timezone.now())
            }, code="server_error")

    async def voice_again(self, data):
        """Listen again to a note of the sender's own that could not be written down."""
        from . import inbound, voice_notes

        user = self.scope["user"]
        if data.get("from") != user.username:
            return await self._send_inbound_refusal("invalid_sender")
        room_id = data.get("chatid")
        if str(room_id) != str(self.room_name):
            return await self._send_inbound_refusal("invalid_room")
        message_id = data.get("message_id")
        if not isinstance(message_id, int) or not await self.get_chatroom_for_user(room_id, user):
            return await self._send_inbound_refusal("not_authorized")
        if not await self.check_rate_limit(user.id):
            return await self._send_inbound_refusal("rate_limited")
        if await sync_to_async(inbound._user_is_muted)(user, room_id):
            return await self._send_inbound_refusal("muted")
        refusal = await voice_notes.listen_again(int(room_id), user, message_id)
        if refusal:
            await self._send_inbound_refusal(refusal)

    async def typing_message(self, event):
        # fan out typing to all group members
        await self.send_message({
            "command": "typing",
            "from": event["from"],
        })

    async def ai_voice_ready(self, event):
        """Kazi voice response is ready"""
        await self.send_message({
            "command": "ai_voice_ready",
            "message_id": event["message_id"],
            "audio_url": event["audio_url"]
        })

    async def voice_transcription_ready(self, event):
        """User voice transcription is ready"""
        await self.send_message({
            "command": "voice_transcription_ready",
            "message_id": event["message_id"],
            "transcript": event["transcript"]
        })

    async def send_message(self, message, code=None, about=None):
        """Send a v1-shaped frame; a v2 socket gets it typed (``code`` marks a refusal, ``about`` the message refused)."""
        if getattr(self, "stream_protocol", 1) == 2:
            message = _v2_frame(message, code, about)
        await self.send(text_data=json.dumps(message))

    async def send_chat_message(self, message, code=None, about=None):
        """Helper to send message to group"""
        await self.send_message(message, code=code, about=about)

    async def _echo_to_socket(self, message, message_json, client_id=None) -> None:
        """Send one saved human message to this socket only (the door sends the room group)."""
        if getattr(self, "stream_protocol", 1) != 2:
            await self.send_chat_message({
                "command": "new_message",
                "message": message_json,
            })
            return
        frame = message_created_frame(message_json, message.turn_id)
        if client_id:
            frame["client_id"] = client_id
        # Direct, never through the layer: a full channel drops a group
        # message silently, so a group send that returns is no receipt.
        await self._send_v2_frames([frame])

    async def _echo_new_message(self, message, message_json) -> None:
        """Echo a saved human message; what comes after it goes on when the sender has just left."""
        try:
            await self._echo_to_everyone(message, message_json)
        except Exception as exc:
            logger.warning("Message %s was not echoed: %s", message.id, type(exc).__name__)

    async def _echo_to_everyone(self, message, message_json) -> None:
        """v1 to the sender, ``message.created`` to every v2 socket."""
        if getattr(self, "stream_protocol", 1) != 2:
            await self.send_chat_message({
                "command": "new_message",
                "message": message_json,
            })
        frame = message_created_frame(message_json, message.turn_id)
        if getattr(self, "stream_protocol", 1) == 2:
            # Direct, never through the layer: a full channel drops a group
            # message silently, so a group send that returns is no receipt.
            await self._send_v2_frames([frame])
        await send_group(
            self.channel_layer,
            self.v2_group_name,
            {
                "type": "stream_v2",
                "frames": [frame],
                "skip_channel": getattr(self, "channel_name", None),
            },
            kind="message.created",
            room_id=getattr(self, "_canonical_room_id", self.room_name),
            user_id=self.scope["user"].id,
        )

    async def _send_v2_frames(self, frames) -> None:
        for frame in frames or []:
            await self.send(text_data=json.dumps(frame))

    def _v2_rendered(self, event) -> bool:
        """Whether this group message carried a v2 render for a v2 socket."""
        return "v2" in event and bool(event.get("v2"))

    def _v2_passes_v1(self, event) -> bool:
        """A v2 socket gets a v1-shaped frame when no v2 render exists."""
        return "v2" not in event or bool(event.get("v2_pass"))

    async def ai_stream_chunk(self, event):
        """Handle streaming AI response chunks."""
        if getattr(self, "stream_protocol", 1) == 2:
            # ai_stream is not a v2 pass-through frame (contract). A v2 socket
            # only ever gets the adapter's typed frames.
            if self._v2_rendered(event):
                await self._send_v2_frames(event.get("v2"))
            return
        await self.send(text_data=json.dumps({
            "command": "ai_stream",
            "chunk": event.get('chunk'),
            "is_final": event.get('is_final', False)
        }))

    async def ai_step_event(self, event):
        """Handle structured orchestration progress updates."""
        if getattr(self, "stream_protocol", 1) == 2:
            # orchestration_step is not a v2 pass-through frame (contract).
            if self._v2_rendered(event):
                await self._send_v2_frames(event.get("v2"))
            return
        await self.send(text_data=json.dumps({
            "command": "orchestration_step",
            "event": event.get("event") or {},
        }))

    async def _words_for_links(self, links):
        from .room_links import words_for

        return await sync_to_async(words_for)(self.scope["user"], int(self.room_name), links)

    async def _name_links(self, entries, messages):
        """Lines about a linked room name it for a reader who is in it."""
        from .room_links import link_of

        links = [
            (entry, link) for entry, message in zip(entries, messages)
            if (link := link_of((await self._decrypt_stored(message))[1]))
        ]
        if links:
            for (entry, _), text in zip(links, await self._words_for_links([link for _, link in links])):
                entry["content"] = text or entry["content"]

    async def _with_link_named(self, event):
        """The same event with the words for this reader. The other sockets get their own."""
        [text] = await self._words_for_links([event["link"]])
        if not text:
            return event
        named = {**event, "message": {**event["message"], "content": text}}
        if event.get("v2"):
            named["v2"] = [{**frame, "message": {**frame["message"], "content": text}} for frame in event["v2"]]
        return named

    async def ai_message_saved(self, event):
        """Send saved AI message to client for proper rendering with dropdown."""
        if event.get("link"):
            event = await self._with_link_named(event)
        if getattr(self, "stream_protocol", 1) == 2:
            if self._v2_rendered(event):
                await self._send_v2_frames(event.get("v2"))
                return
            if not self._v2_passes_v1(event):
                return
        await self.send_message({
            "command": "ai_message_saved",
            "message": event.get('message')
        })

    async def stream_v2(self, event):
        """Deliver v2 frames that are the event's whole render.

        Carries either a ``frames`` list (one emit) or a single ``frame`` (a
        writer outside the run ending a turn).
        """
        if getattr(self, "stream_protocol", 1) != 2:
            return
        frames = event.get("frames")
        if event.get("skip_channel") == self.channel_name:
            return
        if frames is None and event.get("frame") is not None:
            frames = [event["frame"]]
        await self._send_v2_frames(frames)

    @classmethod
    async def get_paginated_messages(cls, chatid, before_id=None, limit=20):
        """Fetch messages with cursor-based pagination.

        Args:
            chatid: The chatroom ID
            before_id: If provided, fetch messages with id < before_id (for loading older)
            limit: Number of messages to fetch (default 20)

        Returns:
            Dict with 'messages', 'has_more', 'oldest_id'
        """
        from .message_steps import with_steps_flag

        def _fetch():
            qs = Message.objects.filter(chatroom__id=chatid)
            if before_id:
                qs = qs.filter(id__lt=before_id)
            # Optimize: select_related to avoid N+1 queries on member.User
            qs = with_steps_flag(qs.select_related('member__User')).order_by('-timestamp')[:limit + 1]
            msgs = list(qs)
            # Check if there are more messages beyond this page
            has_more = len(msgs) > limit
            return msgs[:limit], has_more

        messages, has_more = await sync_to_async(_fetch)()
        oldest_id = messages[-1].id if messages else None
        return {
            'messages': messages,
            'has_more': has_more,
            'oldest_id': oldest_id
        }

    @sync_to_async
    def get_chatroom_for_user(self, chatid, user):
        return Chatroom.objects.filter(id=chatid, participants__User=user).first()

    @classmethod
    async def get_current_chatroom(cls, chatid):
        get_chatroom = sync_to_async(Chatroom.objects.filter(id=chatid).first)
        return await get_chatroom()

    @classmethod
    async def upgrade_legacy_room_key(cls, room):
        """Re-save a legacy plaintext room key so the model encrypts it at rest.

        A full-row save is only needed for that upgrade; ordinary turns must
        not pay for it.
        """
        key = getattr(room, "encryption_key", "") or ""
        if key and not key.startswith("enc:"):
            await sync_to_async(room.save)(update_fields=["encryption_key"])

    @classmethod
    async def get_chatroom_participants(cls, chat):
        """Get all participants in a chatroom"""
        try:
            def _fetch():
                return list(chat.participants.select_related('User').order_by('id'))
            participants_list = await sync_to_async(_fetch)()
            logger.info(f"get_chatroom_participants returned {len(participants_list)} participants")
            return participants_list
        except Exception as e:
            logger.error(f"Error in get_chatroom_participants: {e}")
            logger.error(f"Traceback: {traceback.format_exc()}")
            return []

    async def _decrypt_stored(self, message):
        """Return (content, payload) for a stored message; payload is {} when there is none.

        A loaded message is decrypted once: the result is kept on the instance.
        """
        cached = getattr(message, '_stored_parts', None)
        if cached is not None:
            return cached
        db_content = message.content
        parts = (db_content, {})
        try:
            # The content from DB should be a JSON string with 'data' and 'nonce'
            parsed_payload = json.loads(db_content)
        except (json.JSONDecodeError, TypeError):
            # Old plaintext messages are not JSON.
            parsed_payload = None
        if isinstance(parsed_payload, dict) and 'data' in parsed_payload and 'nonce' in parsed_payload:
            decrypted_payload = await self.decrypt_message(parsed_payload['data'], parsed_payload['nonce'])
            if isinstance(decrypted_payload, dict) and 'content' in decrypted_payload:
                parts = (decrypted_payload['content'], decrypted_payload)
            else:
                parts = (DECRYPT_FAILED, {})
        message._stored_parts = parts
        return parts

    async def message_to_json(self, message):
        """Decrypts message content before sending to the client."""
        try:
            username = await sync_to_async(lambda: message.member.User.username)()
            final_content, payload = await self._decrypt_stored(message)
            from .history import voice_fields
            from .kazi_messages import about_fields, spoken_fields

            return {
                'id': message.id,
                'member': username,
                'content': final_content,
                'timestamp': str(message.timestamp),
                'parent_id': message.parent_id,
                **voice_fields(message, final_content),
                **spoken_fields(message),
                **about_fields(payload.get('origin')),
            }
        except Exception as e:
            logger.error(f"Error in message_to_json: {e}")
            return {
                'member': 'system',
                'content': 'Error processing message',
                'timestamp': str(timezone.now())
            }

    async def get_history_rows(self, room_id, limit=5, room=None):
        """Last N messages, oldest first, as (message_id, username, content, extra).

        The read decrypts each message once and loads a Turn's typed tool-call
        records in one query, then hands the rows to the shared transcript
        builder. The turn runner uses the same sync helper (E12).
        """
        try:
            from .history import get_history_rows
            from .models import Chatroom

            if room is None:
                get_room = sync_to_async(Chatroom.objects.get)
                room = await get_room(id=room_id)
            return await sync_to_async(get_history_rows)(room, limit=limit)
        except Exception as e:
            logger.error(f'Error getting history: {e}')
            return []
