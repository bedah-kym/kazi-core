"""Who is in a room, and what someone new could read there."""
import logging

from django.db.models import Count, Min
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from chatbot.models import Chatroom
from chatbot.room_people import people_of, take_out, work_in
from chatbot.views import person_face, room_face

logger = logging.getLogger(__name__)
NOT_CHECKED = "Could not check this room. Try again."
NOT_OUT = {
    "refused": ("You don't have access to this room", status.HTTP_403_FORBIDDEN),
    "not owner": ("Only the owner can remove someone.", status.HTTP_403_FORBIDDEN),
    "gone": ("They are not in this room.", status.HTTP_404_NOT_FOUND),
    "not checked": (NOT_CHECKED, status.HTTP_503_SERVICE_UNAVAILABLE),
    "last": ("You are the last person here.", status.HTTP_409_CONFLICT),
}


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def list_people(request, room_id):
    """GET /chatbot/api/rooms/<room_id>/people/ : the people, the owner first, and how the room shows now.

    With ?earlier=1 also how many messages someone new could read, or null when that cannot be read.
    With ?leaving=<user id> also what stops when that person goes, or null.
    """
    try:
        people = people_of(room_id)
        if request.user not in people:
            return _not_out("refused")
        room = Chatroom.objects.select_related("persona").get(pk=room_id)
        members = list(room.participants.select_related("User__profile"))
        answer = {
            "people": [
                {"id": person.pk, **person_face(person), "owner": person == people[0], "you": person == request.user}
                for person in people
            ],
            "room": room_face(room, members, request.user),
        }
        if request.GET.get("earlier"):
            answer["earlier"] = _earlier(room)
        if request.GET.get("leaving"):
            answer["leaving"] = _leaving(room_id, people, request.user, request.GET["leaving"])
        return Response(answer)
    except Exception:
        logger.exception("The people in room %s could not be read", room_id)
        return Response({"error": NOT_CHECKED}, status=status.HTTP_503_SERVICE_UNAVAILABLE)


@api_view(["DELETE"])
@permission_classes([IsAuthenticated])
def remove_person(request, room_id, user_id):
    """DELETE /chatbot/api/rooms/<room_id>/people/<user_id>/ : the owner removes someone."""
    return _take_out(request.user, room_id, user_id)


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def leave_room(request, room_id):
    """POST /chatbot/api/rooms/<room_id>/leave/ : who asks is out."""
    return _take_out(request.user, room_id, request.user.pk)


def _take_out(by, room_id, user_id):
    try:
        room = Chatroom.objects.select_related("persona").filter(pk=room_id).first()
        result = take_out(room, by, user_id) if room else "refused"
        if result != "out":
            return _not_out(result)
    except Exception:
        logger.exception("Someone could not be taken out of room %s", room_id)
        return _not_out("not checked")
    logger.info("User %s took user %s out of room %s", by.pk, user_id, room_id)
    return Response({"status": "out"})


def _not_out(why):
    words, code = NOT_OUT[why]
    return Response({"error": words}, status=code)


def _leaving(room_id, people, me, user_id):
    """What stops when this person goes, for them and for the owner. None when it cannot be read or is not theirs to know."""
    try:
        person = next((person for person in people if str(person.pk) == user_id), None)
        if person is None or len(people) == 1 or me not in (person, people[0]):
            return None
        working, approvals = work_in(room_id).get(person.pk, (False, 0))
        return {
            "working": working, "approvals": approvals,
            "next_owner": people[1].username if person == people[0] else None,
        }
    except Exception:
        logger.exception("What stops when someone leaves room %s could not be read", room_id)
        return None


def _earlier(room):
    try:
        found = room.chats.aggregate(messages=Count("pk"), since=Min("timestamp"))
        return {"messages": found["messages"], "since": found["since"] and found["since"].isoformat()}
    except Exception:
        logger.exception("The messages of room %s could not be counted", room.pk)
        return None
