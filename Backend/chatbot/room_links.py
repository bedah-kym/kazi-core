"""Linking two rooms, and the line in the chat that says so (#620).

The saved words never name the other room: everyone here can read them, and so can the search, the export
and Kazi. Its number is saved beside them, and only a reader who is in that room now gets its name.
"""
import logging

from django.db import transaction

from .kazi_messages import ORIGIN_LINKS, broadcast_kazi_message, persist_kazi_message
from .models import Chatroom, RoomContext
from .room_access import is_here, names_of, people_in, with_faces
from .room_people import hold_rooms

logger = logging.getLogger(__name__)


def words(by, name=None):
    if name is None:
        return f"{by} linked another room."
    return f"{by} linked {name}. Kazi reads it only while everyone here is in it."


def link_rooms(room_id, other_id, by):
    """Link two rooms in both directions, for someone who is in both. False when they are not.

    A room with other people is told when the link was made there, or when Kazi reads the other room there from now on.
    """
    with transaction.atomic():
        hold_rooms([room_id, other_id])
        if not all(is_here(pk, by.pk, hold=True) for pk in (room_id, other_id)):
            return False
        contexts = {pk: RoomContext.objects.get_or_create(chatroom_id=pk)[0] for pk in (room_id, other_id)}
        for pk, other in ((room_id, other_id), (other_id, room_id)):
            context = contexts[pk]
            if context.related_rooms.filter(chatroom_id=other).exists():
                continue
            context.related_rooms.add(contexts[other])
            people = people_in(context)
            here = people[pk]
            if len(here) > 1 and (pk == room_id or here <= people.get(other, set())):
                _say(context.chatroom, other, by)
    return True


def _say(room, other_id, by):
    """The link stands when its line cannot be saved: the cards still show it."""
    link = {"room": other_id, "by": by.username}
    text = words(by.username)
    try:
        with transaction.atomic():
            line = persist_kazi_message(room, content=text, origin=ORIGIN_LINKS, link=link, broadcast=False)
    except Exception:
        logger.warning("The line about a link in room %s was not saved", room.pk, exc_info=True)
        return
    # A lambda, not a partial: Django's error log reads the hook's __qualname__.
    transaction.on_commit(
        lambda: broadcast_kazi_message(room, line, text, origin=ORIGIN_LINKS, link=link), robust=True,
    )


def link_of(payload):
    """What a saved line says of its link, or None for any other message."""
    return payload.get("link") if payload.get("origin") == ORIGIN_LINKS else None


def words_for(reader, room_id, links):
    """What each of these lines says to this reader, or None where the saved words stay."""
    try:
        rooms = Chatroom.objects.filter(
            pk__in={room_id, *(link["room"] for link in links)},
            participants__User=reader, participants__User__is_active=True,
        ).select_related("persona").prefetch_related(with_faces()).distinct()
        names = names_of(list(rooms), reader)
        return [words(link["by"], names[link["room"]]) if link["room"] in names else None for link in links]
    except Exception:
        logger.exception("The names of the rooms linked to room %s could not be read", room_id)
        return [None] * len(links)
