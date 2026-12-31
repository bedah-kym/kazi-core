"""Who is in a room, and what someone new could read there."""
import logging

from django.db.models import Count, Min
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from chatbot.models import Chatroom
from chatbot.room_people import people_of
from chatbot.views import person_face, room_face

logger = logging.getLogger(__name__)


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def list_people(request, room_id):
    """GET /chatbot/api/rooms/<room_id>/people/ : the people, the owner first, and how the room shows now.

    With ?earlier=1 also how many messages someone new could read, or null when that cannot be read.
    """
    try:
        people = people_of(room_id)
        if request.user not in people:
            return Response({"error": "You don't have access to this room"}, status=status.HTTP_403_FORBIDDEN)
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
        return Response(answer)
    except Exception:
        logger.exception("The people in room %s could not be read", room_id)
        return Response(
            {"error": "Could not check this room. Try again."}, status=status.HTTP_503_SERVICE_UNAVAILABLE,
        )


def _earlier(room):
    try:
        found = room.chats.aggregate(messages=Count("pk"), since=Min("timestamp"))
        return {"messages": found["messages"], "since": found["since"] and found["since"].isoformat()}
    except Exception:
        logger.exception("The messages of room %s could not be counted", room.pk)
        return None
