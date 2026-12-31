# Signal handlers for the chatbot app are registered here.
# chatbot/apps.py imports this module on startup so any @receiver definitions
# land in one obvious place.
import logging

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models.signals import m2m_changed, post_delete, post_save, pre_delete, pre_save
from django.dispatch import receiver

from chatbot.models import Chatroom, Member

logger = logging.getLogger(__name__)
User = get_user_model()


def _bump_room_access_epoch_now_and_after_commit():
    """Bump now (in-transaction readers) and again at commit.

    A beat that read rows mid-transaction can cache its answer under the epoch
    the first bump created; the post-commit bump makes that entry unreachable
    once the removal is visible.
    """
    from orchestration.security_policy import bump_room_access_epoch

    try:
        bump_room_access_epoch()
    except Exception:
        # A cache error must not abort the kick queued next.
        logger.warning("Immediate room-access bump failed", exc_info=True)
    transaction.on_commit(bump_room_access_epoch, robust=True)


def _send_event(room_id, event):
    try:
        from channels.layers import get_channel_layer

        from chatbot.stream_protocol import send_group_sync

        layer = get_channel_layer()
        if layer is None:
            return
        send_group_sync(
            layer, f"chat_{room_id}", event,
            kind=event.get("type", ""), room_id=room_id,
        )
    except Exception:
        # The change stands and the presence beat is the backstop.
        logger.warning("Room membership event not sent", exc_info=True)


def _after_commit(room_id, event):
    """Deliver a room membership event once the change commits.

    A rolled-back removal sends nothing. A failed send (channel layer down) is
    swallowed: the removal still stands and the presence beat is the backstop.
    """
    def _send():
        _send_event(room_id, event)

    transaction.on_commit(_send)


@receiver(m2m_changed, sender=Chatroom.participants.through)
def _invalidate_room_access_on_membership_change(sender, instance, action, pk_set, **kwargs):
    if action == "post_clear":
        # Rows are already gone; we cannot enumerate the affected users.
        _bump_room_access_epoch_now_and_after_commit()
        _after_commit(instance.id, {"type": "membership_recheck"})
        return
    if action == "pre_add" and not kwargs.get("reverse"):
        from chatbot.room_people import hold_rooms

        hold_rooms([instance.id])
        return
    if action == "pre_remove" and not kwargs.get("reverse"):
        from chatbot.room_people import hold_seats

        hold_seats([instance.id], Member.objects.filter(id__in=pk_set or set()).values("User_id"))
        return
    if action not in ("post_add", "post_remove"):
        return

    from orchestration.security_policy import invalidate_room_access_cache

    user_ids = list(Member.objects.filter(id__in=pk_set or set()).values_list("User_id", flat=True))
    # The person's work ends last: closing their pages must not wait for it.
    if action == "post_remove":
        # A stable cache key can be repopulated by a beat after a commit-time
        # delete; the epoch bump makes every answer read pre-commit unreachable.
        _bump_room_access_epoch_now_and_after_commit()
        if user_ids:
            _after_commit(instance.id, {
                "type": "membership_revoked", "user_ids": user_ids,
            })
            if not kwargs.get("reverse"):
                from chatbot.room_people import people_left

                instance._kazi_ended = people_left(instance.id, user_ids, pk_set)
        return
    invalidate_room_access_cache(user_ids, [instance.id])
    transaction.on_commit(
        lambda: invalidate_room_access_cache(user_ids, [instance.id]),
        robust=True,
    )
    if user_ids and not kwargs.get("reverse"):
        from chatbot.room_people import people_joined

        people_joined(instance.id, user_ids, pk_set)


@receiver(pre_delete, sender=Member)
def _end_work_of_a_deleted_member(sender, instance, **kwargs):
    from chatbot.room_people import person_deleted

    instance._kazi_still_seated = person_deleted(instance)


@receiver(post_delete, sender=Member)
def _end_work_after_a_deleted_member(sender, instance, **kwargs):
    from chatbot.room_people import people_left

    for room_id in getattr(instance, "_kazi_still_seated", ()):
        people_left(room_id, [instance.User_id], [])


@receiver(post_delete, sender=Member)
def _bump_room_access_epoch_on_member_delete(sender, instance, **kwargs):
    # Cascading deletes bypass m2m_changed, so a removed member's room rows can
    # disappear without a precise invalidation signal — nuke the epoch instead.
    _bump_room_access_epoch_now_and_after_commit()


@receiver(post_delete, sender=Chatroom)
def _bump_room_access_epoch_on_room_delete(sender, instance, **kwargs):
    _bump_room_access_epoch_now_and_after_commit()
    # The room cannot name its remaining members; every socket re-checks.
    _after_commit(instance.id, {"type": "membership_recheck"})


@receiver(pre_save, sender=User)
def _remember_active_before_user_save(sender, instance, **kwargs):
    if instance.pk is None:
        instance._kazi_was_active = None
        return
    instance._kazi_was_active = sender.objects.filter(
        pk=instance.pk,
    ).values_list("is_active", flat=True).first()


@receiver(post_save, sender=User)
def _remember_or_kick_on_user_save(sender, instance, created, **kwargs):
    user_id = instance.pk
    update_fields = kwargs.get("update_fields")
    activity_saved = update_fields is None or "is_active" in update_fields
    if not activity_saved:
        # A stale instance can claim active while the DB says otherwise; clear
        # the marker so the next beat reads the DB instead of trusting it.
        from chatbot.access_cache import forget_active

        transaction.on_commit(lambda: forget_active(user_id), robust=True)
        return
    if instance.is_active:
        from chatbot.access_cache import remember_active

        transaction.on_commit(lambda: remember_active(user_id), robust=True)
        return
    was_active = getattr(instance, "_kazi_was_active", None)
    if created or not was_active:
        from chatbot.access_cache import remember_inactive

        transaction.on_commit(lambda: remember_inactive(user_id), robust=True)
        return

    def _deactivated():
        from chatbot.access_cache import remember_inactive

        try:
            remember_inactive(user_id)
        except Exception:
            logger.warning("Inactive flag write failed", exc_info=True)
        try:
            room_ids = list(
                Chatroom.objects.filter(
                    participants__User_id=user_id,
                ).values_list("id", flat=True)
            )
        except Exception:
            logger.warning("Deactivated user's rooms not read", exc_info=True)
            return
        for room_id in room_ids:
            _send_event(room_id, {
                "type": "membership_revoked", "user_ids": [user_id],
            })

    transaction.on_commit(_deactivated, robust=True)
