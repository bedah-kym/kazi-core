# The pages contrast.js opens, and rows for the statuses they can show. Run through run.sh, after seed.py, on the
# harness's throwaway database. It opens each page itself and stops on any error, and also when a page of ours with a
# theme is not in PAGES: a page nobody opens is a page nobody checks.
import json
import os
import re
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import Client
from django.test.utils import setup_test_environment
from django.utils import timezone

from chatbot.models import Chatroom, Reminder, RoomContext, RoomNote
from notifications.models import Notification
from payments.models import PaymentRequest
from payments.services import WalletService
from travel.models import Itinerary, ItineraryItem
from users.models import PlatformInvite, TrialApplication, TrialInvite, UserIntegration, WalletTransaction
from workflows.models import (
    DeferredWorkflowExecution, Persona, StandingGrant, UserWorkflow, WorkflowApprovalRecord, WorkflowExecution,
    WorkflowImprovementSuggestion, WorkflowTrigger, WorkflowVersion,
)

_dir = os.environ.get("HARNESS_DB_DIR", "")
_db = settings.DATABASES["default"]
if not (
    settings.DEBUG
    and _dir
    and _db["ENGINE"] == "django.db.backends.sqlite3"
    and Path(str(_db["NAME"])).resolve().parent == Path(_dir).resolve()
):
    raise SystemExit("seed_pages.py refuses to run: only for the harness's throwaway database. Use e2e/harness/run.sh.")

User = get_user_model()
seed_path = Path(_dir) / "seed.json"
seed = json.loads(seed_path.read_text())
demo = User.objects.get(username=seed["username"])
demo.is_superuser = True  # the trial applications page asks for it
demo.save(update_fields=["is_superuser"])
now = timezone.now()

SEVERITIES = ["info", "success", "warning", "error"]
for i, (event, _) in enumerate(Notification.EVENT_TYPES):
    Notification.objects.create(user=demo, event_type=event, severity=SEVERITIES[i % 4], title=f"Sample {event}", body="A short line of text.")

for priority, status in (("low", "pending"), ("medium", "pending"), ("high", "pending"), ("low", "sent"), ("medium", "failed"), ("high", "cancelled")):
    Reminder.objects.create(user=demo, content=f"Call Amina ({priority}, {status})", scheduled_time=now + timedelta(hours=3),
                            priority=priority, status=status, via_whatsapp=True)

context, _ = RoomContext.objects.update_or_create(chatroom=Chatroom.objects.get(pk=seed["ai_room"]), defaults={
    "active_topics": ["launch", "budget"], "memory_facts": [{"key": "city", "value": "Nairobi", "confidence": 0.9}],
    "memory_preferences": [{"key": "tone", "value": "short", "confidence": 0.8}]})
for kind, _ in RoomNote.NOTE_TYPES:
    RoomNote.objects.create(room_context=context, created_by=demo, note_type=kind, content=f"A {kind} note")

definition = {"steps": [{"id": "draft", "service": "email", "action": "send_email", "params": {"to": "example@example.com"}}], "triggers": []}
flows = [
    UserWorkflow.objects.create(user=demo, name=f"Follow up ({status})", description="Checks replies and drafts a follow-up.",
                                definition=definition, status=status, last_executed_at=now, execution_count=4)
    for status in ("active", "paused", "failed")
]
for hour, state in enumerate(("active", "paused", "unavailable")):
    WorkflowTrigger.objects.create(workflow=flows[0], trigger_type="schedule", event=state, schedule_cron=f"0 {hour} * * *", schedule_status=state,
                                   schedule_last_error="No scheduler" if state == "unavailable" else None)
runs = {}
for status, _ in WorkflowExecution.STATUS_CHOICES:
    failed = status == "failed"
    runs[status] = WorkflowExecution.objects.create(
        workflow=flows[0], temporal_workflow_id=f"sample-{status}", status=status, current_step="draft",
        waiting_on="approval" if status == "waiting" else None, result={"draft": {"status": "success"}},
        error_message="The mail server said no." if failed else None, failure_summary="Step draft failed" if failed else None,
        recovery_suggestion="Reconnect Gmail, then run it again." if failed else None)

APPROVAL = {"step_id": "draft", "service": "email", "action": "send_email", "approval_message": "Send the follow-up to Amina?",
            "sanitized_params": {"to": "example@example.com", "subject": "Following up"}, "requested_by": demo}
waiting = runs["waiting"]
waiting.pending_approval = WorkflowApprovalRecord.objects.create(workflow=flows[0], execution=waiting, expires_at=now + timedelta(hours=2), **APPROVAL)
waiting.save(update_fields=["pending_approval"])
for status, _ in WorkflowApprovalRecord.STATUS_CHOICES:
    if status != "pending":
        WorkflowApprovalRecord.objects.create(workflow=flows[0], execution=runs["completed"], status=status, reviewed_by=demo, reviewed_at=now,
                                              review_comment="Looks right.", **APPROVAL)
for status, _ in DeferredWorkflowExecution.STATUS_CHOICES:
    DeferredWorkflowExecution.objects.create(workflow=flows[0], user=demo, status=status, attempts=2, next_attempt_at=now + timedelta(minutes=5),
                                             last_error="The scheduler did not answer.", recovery_hint="Run it again later.")
WorkflowImprovementSuggestion.objects.create(workflow=flows[0], execution=runs["failed"], user=demo, suggestion_type="retry", title="Retry the draft step",
                                             summary="It failed twice this week.", proposed_changes={"retries": 2})
StandingGrant.objects.create(user=demo, workflow=flows[0], decision="always_allow", capability_scope=["email.send_email"], expires_at=now + timedelta(days=30))
newer = {**definition, "steps": [{**definition["steps"][0], "params": {"to": "example@example.com", "subject": "Hello"}}]}
for number, body in enumerate((definition, newer), 1):
    WorkflowVersion.objects.get_or_create(workflow=flows[0], version=number, defaults={"definition": body, "change_summary": f"Version {number}"})

persona = Persona.objects.create(user=demo, name="Asha", description="Keeps the books.")

trips = [
    Itinerary.objects.create(user=demo, title=f"Mombasa ({status})", description="Beach and meetings", start_date=now,
                             end_date=now + timedelta(days=4), budget_ksh=Decimal("45000"), status=status)
    for status in ("active", "draft", "completed", "archived")
]
for i, (kind, _) in enumerate(ItineraryItem.ITEM_TYPE_CHOICES):
    ItineraryItem.objects.create(itinerary=trips[0], item_type=kind, title=f"A {kind}", start_datetime=now + timedelta(hours=i),
                                 location_name="Mombasa", provider="Sample", status=["planned", "booked", "completed", "cancelled"][i % 4])

wallet = WalletService.get_or_create_user_wallet(demo)
for kind, amount in (("CREDIT", "1500.00"), ("DEBIT", "300.00")):
    for status, _ in WalletTransaction.STATUS_CHOICES:
        WalletTransaction.objects.create(wallet=wallet, type=kind, amount=Decimal(amount), status=status, description=f"Sample {kind.lower()}",
                                         reference=f"REF-{kind}-{status}")
invoices = {
    status: PaymentRequest.objects.create(issuer=demo, amount=Decimal("2500.00"), description="Design work", status=status, expires_at=now + timedelta(days=7))
    for status, _ in PaymentRequest.STATUS_CHOICES
}
for kind in ("whatsapp", "gmail"):
    UserIntegration.objects.create(user=demo, integration_type=kind, is_connected=True, connected_at=now, metadata={"gmail_address": "example@example.com"})

for status, _ in TrialApplication.STATUS_CHOICES:
    TrialApplication.objects.create(name=f"Sample {status}", email=f"{status}@example.com", company="Sample Ltd", status=status)
for status, _ in TrialInvite.STATUS_CHOICES:
    TrialInvite.objects.create(email=f"{status}@example.com", status=status, sent_by=demo, sent_at=now)
for status, _ in PlatformInvite.STATUS_CHOICES:
    PlatformInvite.objects.create(invited_by=demo, email=f"{status}@example.com", status=status, invite_depth=1, expires_at=now + timedelta(days=7))

newcomer = User.objects.create_user("demo-new", "new@example.com")  # still in setup
export = f"/chatbot/rooms/{seed['ai_room']}/export/"
runs_at = "/workflows/executions"
PAGES = {
    demo: {
        "chat": f"/chatbot/home/{seed['ai_room']}/", "team-chat": f"/chatbot/home/{seed['team_room']}/",
        "dashboard": "/accounts/dashboard/", "settings": "/accounts/settings/", "reminders": "/accounts/reminders/",
        "personas": "/accounts/personas/", "persona-edit": f"/accounts/personas/{persona.pk}/edit/", "skills": "/accounts/skills/",
        "trial-applications": "/accounts/trial/applications/", "notifications": "/notifications/",
        "workflows": "/workflows/", "inbox": "/workflows/inbox/", "runs": f"/workflows/{flows[0].pk}/executions/",
        "versions": f"/workflows/{flows[0].pk}/versions/?from=1&to=2",
        **{f"run-{status}": f"{runs_at}/{run.pk}/" for status, run in runs.items()},
        "plan-trip": "/travel/plan/", "trips": "/travel/itineraries/", "trip": f"/travel/view/{trips[0].pk}/",
        "wallet": "/payments/wallet/", "transactions": "/payments/transactions/", "invoice-new": "/payments/invoice/create/",
        **{f"invoice-{status.lower()}": f"/payments/invoice/{invoice.reference_id}/" for status, invoice in invoices.items()},
        "export": export, "export-dates": f"{export}?range=custom",
    },
    newcomer: {f"setup-{step}": f"/accounts/onboarding/?step={step}" for step in range(1, 6)},
    None: {"sign-in": "/accounts/login/", "sign-up": f"/accounts/register/?invite={seed['invite_token']}"},
}

setup_test_environment()  # so a response names the templates it used
rendered = set()
seed["pages"] = []
for person, pages in PAGES.items():
    client = Client()
    if person:
        client.force_login(person)
    session = client.cookies[settings.SESSION_COOKIE_NAME].value if person else None
    for name, path in pages.items():
        response = client.get(path)
        if response.status_code != 200:
            raise SystemExit(f"seed_pages.py: {name} answered {response.status_code} at {path}")
        rendered |= {template.name for template in response.templates}
        seed["pages"].append({"name": name, "path": path, "session": session})

sources = {
    file.as_posix().split("/templates/")[-1]: file.read_text(encoding="utf-8")
    for file in Path(settings.BASE_DIR).glob("*/templates/**/*.html")
}
parents = {name: found.group(1) for name, text in sources.items() if (found := re.search(r"""{%\s*extends\s+['"]([^'"]+)""", text))}


def themed(name):
    return name in sources and ("js/theme.js" in sources[name] or themed(parents.get(name)))


unopened = sorted(name for name in sources if themed(name) and name not in parents.values() and name not in rendered)
if unopened:
    raise SystemExit(f"seed_pages.py: no page in PAGES shows {', '.join(unopened)}")
seed_path.write_text(json.dumps(seed, indent=2))
print(f"harness pages written: {len(seed['pages'])}")
