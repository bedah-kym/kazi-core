# Seed for the F-01 visual and metric harness. Run through Django against a
# throwaway database only:
#   python Backend/manage.py shell < e2e/harness/seed.py
# Writes the demo session cookie and room ids to $HARNESS_SEED_OUT
# (default: e2e/harness/out/seed.json). Idempotent: a rerun reuses the rows.
import json
import os
from datetime import timedelta
from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import Client
from django.utils import timezone

from chatbot.kazi_messages import ORIGIN_TURN, encrypt_content_for_room, get_kazi_member, persist_kazi_message
from chatbot.models import Chatroom, Member, Message
from users.models import PlatformInvite, Workspace

if not settings.DEBUG:
    raise SystemExit("seed.py refuses to run with DEBUG off: use a throwaway database")

User = get_user_model()
PASSWORD = "harness-pass-not-secret"  # nosec B105 - throwaway demo account on a throwaway DB


def ensure_user(username, email):
    user = User.objects.filter(username=username).first()
    if user is None:
        user = User.objects.create_user(username=username, email=email, password=PASSWORD)
    ws, _ = Workspace.objects.get_or_create(user=user, defaults={"owner": user})
    ws.onboarding_completed = True
    # Free is throttled to 60 API calls a minute; one harness run makes more
    # than that, and a 429 swaps the chat context panel for an error card.
    ws.plan = "pro"
    ws.trial_active = False
    ws.save()
    profile = getattr(user, "profile", None)
    if profile is not None and hasattr(profile, "onboarding_completed"):
        profile.onboarding_completed = True
        profile.save()
    return user


def member_for(user):
    member = Member.objects.filter(User=user).first()
    return member or Member.objects.create(User=user)


def add_user_message(room, member, text, at):
    encrypted = encrypt_content_for_room(room, text)
    msg = Message.objects.create(member=member, content=json.dumps(encrypted), timestamp=at)
    room.chats.add(msg)


demo = ensure_user("demo", "demo@example.com")
mate1 = ensure_user("demo-amina", "amina@example.com")
mate2 = ensure_user("demo-otieno", "otieno@example.com")
demo_m, kazi_m = member_for(demo), get_kazi_member()
# The skill library page is staff-only; a self-hosted owner is staff.
if not demo.is_staff:
    demo.is_staff = True
    demo.save(update_fields=["is_staff"])
# Registration is invite-only; without a token /accounts/register/ redirects away.
invite = PlatformInvite.objects.filter(invited_by=demo, email="newcomer@example.com").first()
if invite is None:
    invite = PlatformInvite.objects.create(invited_by=demo, email="newcomer@example.com", invite_depth=1,
                                           expires_at=timezone.now() + timedelta(days=3650))

# The signal gives every new user a General (AI) room: demo + Kazi.
ai_room = (
    Chatroom.objects.filter(participants=demo_m).filter(participants=kazi_m)
    .exclude(participants__User__username__startswith="demo-").order_by("id").first()
)
if ai_room.chats.count() <= 1:
    base = timezone.now() - timedelta(minutes=30)
    add_user_message(ai_room, demo_m, "Can you summarise what's on my plate this week?", base)
    persist_kazi_message(
        ai_room, origin=ORIGIN_TURN, broadcast=False,
        content="Here's your week: three meetings, one invoice due Friday, and the Nairobi trip "
                "draft still needs dates. Want me to block focus time on Wednesday?",
    )
    add_user_message(ai_room, demo_m, "Yes, block Wednesday morning please.", base + timedelta(minutes=2))
    persist_kazi_message(ai_room, origin=ORIGIN_TURN, broadcast=False,
                         content="Done: Wednesday 09:00-12:00 is now marked as focus time.")

team_room = Chatroom.objects.filter(participants=member_for(mate1)).filter(participants=demo_m).first()
if team_room is None:
    team_room = Chatroom.objects.create()
    team_room.participants.add(demo_m, member_for(mate1), member_for(mate2), kazi_m)
    base = timezone.now() - timedelta(minutes=20)
    add_user_message(team_room, member_for(mate1), "Morning all, the client deck is in the shared folder.", base)
    add_user_message(team_room, member_for(mate2), "Thanks! I'll review the pricing slide before noon.", base + timedelta(minutes=1))
    add_user_message(team_room, demo_m, "Great, let's sync at 2pm.", base + timedelta(minutes=3))

client = Client()
client.force_login(demo)
out = {
    "username": demo.username,
    "email": demo.email,
    "password": PASSWORD,
    "session_cookie": settings.SESSION_COOKIE_NAME,
    "session_key": client.cookies[settings.SESSION_COOKIE_NAME].value,
    "ai_room": ai_room.id,
    "team_room": team_room.id,
    "invite_token": invite.token,
}
out_path = Path(os.environ.get("HARNESS_SEED_OUT") or Path(settings.BASE_DIR).parent / "e2e" / "harness" / "out" / "seed.json")
out_path.parent.mkdir(parents=True, exist_ok=True)
out_path.write_text(json.dumps(out, indent=2))
print(f"harness seed written to {out_path}: ai_room={ai_room.id} team_room={team_room.id}")
