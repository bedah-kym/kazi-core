# A sample of every status a page can show, for contrast.js. Run through run.sh, after seed.py, on the
# harness's throwaway database. Any error stops it: a page without its rows would be checked empty.
import json
import os
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import Client
from django.utils import timezone

from chatbot.models import Chatroom, Reminder, RoomContext, RoomNote
from notifications.models import Notification
from payments.models import PaymentRequest
from payments.services import WalletService
from travel.models import Itinerary, ItineraryItem
from users.models import TrialApplication, WalletTransaction
from workflows.models import Persona, UserWorkflow, WorkflowExecution, WorkflowTrigger

_dir = os.environ.get("HARNESS_DB_DIR", "")
if not _dir or Path(str(settings.DATABASES["default"]["NAME"])).resolve().parent != Path(_dir).resolve():
    raise SystemExit("seed_pages.py: only for the harness's throwaway database")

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

persona = Persona.objects.create(user=demo, name="Asha", slug="asha", description="Keeps the books.", instructions="Be brief.")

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
    WalletTransaction.objects.create(wallet=wallet, type=kind, amount=Decimal(amount), description=f"Sample {kind.lower()}", reference=f"REF-{kind}")
invoice = PaymentRequest.objects.create(issuer=demo, amount=Decimal("2500.00"), description="Design work", expires_at=now + timedelta(days=7))

for status, _ in TrialApplication.STATUS_CHOICES:
    TrialApplication.objects.create(name=f"Sample {status}", email=f"{status}@example.com", company="Sample Ltd", status=status)

client = Client()
client.force_login(User.objects.create_user("demo-new", "new@example.com"))  # still in setup
seed["new_session_key"] = client.cookies[settings.SESSION_COOKIE_NAME].value
seed["pages"] = {
    "persona-edit": f"/accounts/personas/{persona.pk}/edit/",
    "runs": f"/workflows/{flows[0].pk}/executions/",
    "run-waiting": f"/workflows/executions/{runs['waiting'].pk}/",
    "run-failed": f"/workflows/executions/{runs['failed'].pk}/",
    "trip": f"/travel/view/{trips[0].pk}/",
    "invoice": f"/payments/invoice/{invoice.reference_id}/",
}
seed_path.write_text(json.dumps(seed, indent=2))
print(f"harness page samples written: {len(seed['pages'])} more pages")
