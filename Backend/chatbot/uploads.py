"""Opens files kept on this server's own disk, for the people who may see them.

A room's files live at <folder>/<room id>/<file name>, so the address alone names
the room. Links to cloud storage point there and never reach this view.
"""
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

from asgiref.sync import sync_to_async
from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.core.exceptions import SuspiciousFileOperation
from django.http import Http404, HttpResponse, HttpResponseNotModified, StreamingHttpResponse
from django.utils._os import safe_join
from django.utils.http import http_date
from django.views.decorators.http import require_safe
from django.views.static import was_modified_since

from .history import DECRYPT_FAILED, decrypt_stored
from .models import Chatroom, Message

ROOM_FOLDERS = {'chat_uploads', 'documents', 'voice', 'voice_notes', 'ai_speech'}
# Shown in the browser. Everything else is a download, so it can never run as one of our pages.
INLINE_TYPES = {
    '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.png': 'image/png', '.gif': 'image/gif', '.webp': 'image/webp',
    '.mp3': 'audio/mpeg', '.wav': 'audio/wav', '.webm': 'audio/webm', '.ogg': 'audio/ogg', '.m4a': 'audio/mp4',
    '.pdf': 'application/pdf', '.txt': 'text/plain; charset=utf-8',
}
CHUNK = 256 * 1024
# The page sends the message right after the upload; a slow phone gets some room.
OLD_FILE_WINDOW = timedelta(minutes=15)


def room_file(folder, room_id, file_name) -> str:
    return f'{folder}/{room_id}/{file_name}'


def _in_room(user, room_id) -> bool:
    # Read from the database every time: a cached "yes" would outlive a removal.
    return Chatroom.objects.filter(id=room_id, participants__User=user).exists()


def _room_of_old_file(name, path):
    """Older files carry no room id. Theirs is the room of the first message that named them.

    Only messages sent just after the file was saved count: anyone can post a
    link they once saw into a room of their own later, and that must open nothing.
    It relies on the file's date, so a restore must keep the dates.
    """
    if name.startswith('voice/'):
        messages = Message.objects.filter(audio_url=settings.MEDIA_URL + name).order_by('id')
        return messages.values_list('chatroom', flat=True).first()
    saved = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)
    near = Message.objects.filter(timestamp__range=(saved - timedelta(minutes=1), saved + OLD_FILE_WINDOW))
    for message in near.order_by('timestamp', 'id').prefetch_related('chatroom_set'):
        for room in message.chatroom_set.all():
            stored = decrypt_stored(room, message)
            if stored == (DECRYPT_FAILED, {}):  # it may be the one that sent this file, so a later one proves nothing
                return None
            if name in stored[0]:
                return room.id
    return None


def _may_open(user, name, path) -> bool:
    folder, *rest = name.split('/')
    if folder == 'avatars':
        return len(rest) == 1
    if folder == 'persona_avatars':
        return (user.personas.filter(avatar=name).exists()
                or Chatroom.objects.filter(persona__avatar=name, participants__User=user).exists())
    if folder not in ROOM_FOLDERS:
        return False
    if len(rest) == 2:  # exactly: one more part could be a ".." into another room
        return re.fullmatch(r'[0-9]{1,18}', rest[0]) is not None and _in_room(user, int(rest[0]))
    room_id = _room_of_old_file(name, path) if len(rest) == 1 else None
    return room_id is not None and _in_room(user, room_id)


def _find(name):
    """The file on disk, or None."""
    if re.search(r'[\\:\x00]', name):  # a backslash is a second kind of slash on Windows
        return None
    try:
        path = Path(safe_join(settings.MEDIA_ROOT, name))
        return path if path.is_file() else None
    except (SuspiciousFileOperation, OSError):  # OSError: a name longer than the disk allows
        return None


def _asked_part(header, size):
    """(first byte, last byte) the browser asked for, or None for the whole file."""
    match = re.fullmatch(r'bytes=([0-9]{0,18})-([0-9]{0,18})', header)
    if not match or match[0] == 'bytes=-':
        return None
    first, last = match.groups()
    if not first:
        return max(size - int(last), 0), size - 1
    return int(first), min(int(last), size - 1) if last else size - 1


async def _read(path, start, length):
    file = await sync_to_async(open, thread_sensitive=False)(path, 'rb')
    try:
        await sync_to_async(file.seek, thread_sensitive=False)(start)
        while length > 0:
            data = await sync_to_async(file.read, thread_sensitive=False)(min(CHUNK, length))
            if not data:
                return
            length -= len(data)
            yield data
    finally:
        file.close()


@login_required
@require_safe
def open_upload(request, name):
    path = _find(name)
    # One answer for "no such file" and "not yours", so an address tells an outsider nothing.
    if path is None or not _may_open(request.user, name, path):
        raise Http404
    stat = path.stat()
    if not was_modified_since(request.headers.get('If-Modified-Since'), stat.st_mtime):
        return HttpResponseNotModified()

    start, end, status = 0, stat.st_size - 1, 200
    part = _asked_part(request.headers.get('Range', ''), stat.st_size)
    if part:  # Safari plays no audio, and no browser can seek, without this
        start, end, status = *part, 206
        if start > end:
            return HttpResponse(status=416, headers={'Content-Range': f'bytes */{stat.st_size}'})

    kind = INLINE_TYPES.get(path.suffix.lower())
    length = 0 if request.method == 'HEAD' else end - start + 1  # the server would read the whole file to send nothing
    response = StreamingHttpResponse(
        _read(path, start, length), status=status, content_type=kind or 'application/octet-stream',
    )
    response['Content-Length'] = end - start + 1
    response['Accept-Ranges'] = 'bytes'
    if status == 206:
        response['Content-Range'] = f'bytes {start}-{end}/{stat.st_size}'
    if kind is None:
        response['Content-Disposition'] = 'attachment'
    response['Last-Modified'] = http_date(stat.st_mtime)
    # Kept by this browser only, and asked again each time, so a removed member loses it.
    response['Cache-Control'] = 'private, no-cache'
    return response
