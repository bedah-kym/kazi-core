"""Who will see this here, and may each of them see it there? Asked before text of one room is used in another."""
import logging

from .kazi_messages import KAZI_USERNAME
from .models import Chatroom

logger = logging.getLogger(__name__)


def people_in(room_ids):
    """The people in each room, without Kazi: ``{room id: {user id}}``."""
    people = {room_id: set() for room_id in room_ids}
    members = Chatroom.participants.through.objects.filter(
        chatroom_id__in=people,
    ).exclude(member__User__username=KAZI_USERNAME)
    for room_id, user_id in members.values_list("chatroom_id", "member__User_id"):
        people[room_id].add(user_id)
    return people


def seen_by_everyone_in(room_id, other_ids):
    """The people in the room, and which other rooms every one of them can open.

    When the people cannot be read, both are empty.
    """
    try:
        people = people_in({room_id, *other_ids})
    except Exception:
        logger.exception("The people in room %s could not be read", room_id)
        return set(), set()
    here = people.pop(room_id)
    return here, {other for other, there in people.items() if here and here <= there}
