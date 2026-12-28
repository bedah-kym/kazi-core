"""Who will see this here, and may each of them see it there? Asked before text of one room is used in another."""
import logging

from .kazi_messages import KAZI_USERNAME
from .models import Chatroom

logger = logging.getLogger(__name__)


def is_here(room_id, user_id, *, hold=False):
    """Is this person in the room, with an account that is on? When it cannot be read: no.

    With ``hold``, inside a transaction, nobody can take them out until it ends.
    Use it for a write that is only right while they are here.
    """
    try:
        seats = Chatroom.participants.through.objects.filter(
            chatroom_id=room_id, member__User_id=user_id, member__User__is_active=True,
        )
        if hold:
            return bool(list(seats.select_for_update(no_key=True, of=("self",)).order_by("pk")))
        return seats.exists()
    except Exception:
        logger.exception("Whether someone is in room %s could not be read", room_id)
        return False


def people_in(context):
    """The people in a room and in each room linked to it, without Kazi: ``{room id: {user id}}``.

    One read for all of them: every turn pays for it.
    """
    seats = Chatroom.participants.through.objects.exclude(
        member__User__username=KAZI_USERNAME,
    ).values_list("chatroom_id", "member__User_id")
    linked = context.related_rooms.values("chatroom_id")
    people = {context.chatroom_id: set()}
    for room_id, user_id in seats.filter(chatroom_id=context.chatroom_id).union(seats.filter(chatroom_id__in=linked)):
        people.setdefault(room_id, set()).add(user_id)
    return people


def seen_by_everyone_in(context):
    """The people in the room, and which of its linked rooms every one of them can open.

    When the people cannot be read, both are empty.
    """
    try:
        people = people_in(context)
    except Exception:
        logger.exception("The people in room %s could not be read", context.chatroom_id)
        return set(), set()
    here = people.pop(context.chatroom_id)
    return here, {other for other, there in people.items() if here and here <= there}
