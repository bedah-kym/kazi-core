"""
Linked Rooms API Views
Endpoints for bidirectional room linking (shared context).
"""
import logging

from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework import status

from chatbot.context_manager import ContextManager
from chatbot.models import Chatroom, RoomContext
from chatbot.room_access import names_of, people_in, with_faces
from chatbot.room_links import link_rooms

logger = logging.getLogger(__name__)


def _reading(ctx):
    """The people in this room and in those linked to it, and what Kazi reads of each one here.

    Raises when it cannot be told: a page must not say "Reading" on a guess.
    """
    people = people_in(ctx)
    here = people.pop(ctx.chatroom_id)
    read = ContextManager.read_from_links(ctx.chatroom, here)
    if {other for other, there in people.items() if here <= there} != set(read):
        raise RuntimeError("the people changed, or could not be read, meanwhile")
    return here, people, read


def _card(room, name, here, there, read, links_back):
    """What the page says of one link."""
    held = read or {"notes": 0, "summary_date": None, "contacts": 0, "left_out": False}
    why = None
    if read is None:
        why = "not everyone"
    elif held["left_out"] and not (held["notes"] or held["summary_date"] or held["contacts"]):
        why = "no space"
    return {
        "id": room.pk,
        "name": name,
        "state": "quiet" if why else "reading",
        "why": why,
        "notes": held["notes"],
        "summary_date": held["summary_date"],
        "contacts": held["contacts"],
        "cannot_see": sorted(m.User.username for m in room.participants.all() if m.User_id in there - here),
        "only_you": len(here) == 1 and there == here,
        "reads_this": links_back and there <= here,
    }


@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated])
def list_or_link_rooms(request, room_id):
    """
    GET  /api/rooms/<room_id>/linked/  — List linked rooms + linkable rooms
    POST /api/rooms/<room_id>/linked/  — Link a room (body: {target_room_id})
    """
    # Verify user is participant
    if not Chatroom.objects.filter(id=room_id, participants__User=request.user).exists():
        return Response({"error": "Access denied"}, status=status.HTTP_403_FORBIDDEN)

    ctx, _ = RoomContext.objects.get_or_create(chatroom_id=room_id)

    if request.method == 'GET':
        # Linked rooms, for people who are in them too
        linked = [related_ctx.chatroom for related_ctx in ctx.related_rooms.filter(
            chatroom__participants__User=request.user
        ).select_related('chatroom__persona').prefetch_related(with_faces("chatroom__")).distinct()]

        # Linkable: user's other rooms minus already-linked and self
        linked_ids = {room.pk for room in linked} | {room_id}
        user_rooms = Chatroom.objects.filter(
            participants__User=request.user
        ).exclude(id__in=linked_ids).select_related("persona").prefetch_related(with_faces()).distinct()

        try:
            here, people, read = _reading(ctx)
            names = names_of([ctx.chatroom, *linked, *user_rooms], request.user)
            back = set(RoomContext.objects.filter(related_rooms=ctx).values_list("chatroom_id", flat=True))
            cards = [
                _card(room, names[room.pk], here, people[room.pk], read.get(room.pk), room.pk in back)
                for room in linked
            ]
        except Exception:
            logger.exception("What Kazi reads in room %s could not be told", room_id)
            return Response(
                {"error": "Could not check which rooms Kazi reads. Try again."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        return Response({
            "own": len(here) == 1,
            "linked": cards,
            "linkable": [{"id": room.pk, "name": names[room.pk]} for room in user_rooms],
        })

    # POST — link a room
    target_room_id = request.data.get('target_room_id')
    if not target_room_id:
        return Response({"error": "target_room_id is required"}, status=status.HTTP_400_BAD_REQUEST)

    # Verify user is participant in target room
    if not Chatroom.objects.filter(id=target_room_id, participants__User=request.user).exists():
        return Response(
            {"error": "You must be a participant in both rooms to link them"},
            status=status.HTTP_403_FORBIDDEN,
        )

    if int(target_room_id) == room_id:
        return Response({"error": "Cannot link a room to itself"}, status=status.HTTP_400_BAD_REQUEST)

    if not link_rooms(room_id, int(target_room_id), request.user):  # they went from one of them meanwhile
        return Response(
            {"error": "You must be a participant in both rooms to link them"},
            status=status.HTTP_403_FORBIDDEN,
        )

    return Response({"success": True, "linked_room_id": target_room_id}, status=status.HTTP_201_CREATED)


@api_view(['DELETE'])
@permission_classes([IsAuthenticated])
def unlink_room(request, room_id, target_room_id):
    """
    DELETE /api/rooms/<room_id>/linked/<target_room_id>/  — Unlink a room
    """
    for needed in (room_id, target_room_id):
        if not Chatroom.objects.filter(id=needed, participants__User=request.user).exists():
            return Response({"error": "Access denied"}, status=status.HTTP_403_FORBIDDEN)

    try:
        ctx = RoomContext.objects.get(chatroom_id=room_id)
        target_ctx = RoomContext.objects.get(chatroom_id=target_room_id)
    except RoomContext.DoesNotExist:
        return Response({"error": "Room context not found"}, status=status.HTTP_404_NOT_FOUND)

    # Bidirectional unlink
    ctx.related_rooms.remove(target_ctx)
    target_ctx.related_rooms.remove(ctx)

    return Response({"success": True})
