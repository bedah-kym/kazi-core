"""#551: a workflow started from the chat runs its steps with the details the model wrote.

Every test goes through the real handoff. Only Temporal's own calls and the outside world are replaced.
"""
import asyncio
import json
from datetime import datetime
from datetime import timezone as dt_timezone
from unittest.mock import AsyncMock, MagicMock, patch

from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from django.core.cache import caches
from django.test import SimpleTestCase, TransactionTestCase, override_settings
from django.utils import timezone

from chatbot.models import Chatroom, Member
from orchestration.agent_loop import META_TOOL_DEFINITIONS, _create_workflow_handoff
from orchestration.connector_registry import discover_connectors, reset_registry
from travel.models import Itinerary, ItineraryItem
from workflows import temporal_integration as ti
from workflows import workflow_agent
from workflows.activity_executors import execute_workflow_step
from workflows.models import UserWorkflow, WorkflowDraft, WorkflowExecution

TRIP = {"title": "Mombasa Weekend", "start_date": "2026-12-27", "end_date": "2026-12-29"}
NOTE = {"to": "example@example.com", "subject": "Weekly report", "text": "The report is ready."}
WEATHER = {"action": "get_weather", "params": {"city": "Nairobi"}}
RUN_KNOWS = ("trigger", "workflow", "user_id", "room_id", "execution_id", "preferences")
DAILY = {"trigger_type": "schedule", "schedule": "0 9 * * *", "timezone": "Africa/Nairobi"}


def set_up_here(case, *actions):
    """The install has these tools, whatever keys the test machine has."""
    connector = MagicMock(execute=AsyncMock(return_value={"status": "success"}))
    tools = patch.dict(discover_connectors(), dict.fromkeys(actions, connector))
    tools.start()
    case.addCleanup(tools.stop)


class HandoffCase(TransactionTestCase):
    def setUp(self):
        caches["default"].clear()
        self.addCleanup(caches["default"].clear)
        self.user = get_user_model().objects.create_user(username="planner", password="fake-token")  # nosec B106
        member, _ = Member.objects.get_or_create(User=self.user)
        self.room = Chatroom.objects.create()
        self.room.participants.add(member)
        set_up_here(self, "send_email", "get_weather")

    def _handoff(self, *steps, **extra):
        """What the chat model is told, for the steps it wrote as the JSON text the tool asks for."""
        with patch("workflows.creation.create_schedule_for_trigger", AsyncMock()):
            return async_to_sync(_create_workflow_handoff)(
                {"description": "Plan the week", "steps": json.dumps(steps), **extra},
                {"user_id": self.user.id, "room_id": self.room.id})

    def _saved_steps(self):
        return UserWorkflow.objects.get().definition["steps"]

    def _run_saved(self, answered=True):
        """Run the saved workflow through the real run code, with a yes to each approval, or no answer in time.

        Returns the details each approval showed, and the details each step ran with.
        """
        shown, used, run = [], [], ti.DynamicUserWorkflow()
        saved = UserWorkflow.objects.get()
        execution = WorkflowExecution.objects.create(
            workflow=saved, temporal_workflow_id="wf-saved", trigger_type="schedule", trigger_data={}, status="running")

        async def execute_activity(activity, args=None, **_options):
            if activity is ti.create_approval_record:
                shown.append((args[4], args[5], args[7]))
            elif activity is ti.run_step_activity:
                used.append((args[0].get("service"), args[0]["action"], args[0].get("params")))
                if args[0]["action"] == "send_email":
                    return {"status": "success"}
                return await activity(*args)
            return None

        async def wait_condition(_condition, timeout=None):
            if not answered:
                raise asyncio.TimeoutError
            run._approval_response = {"decision": "approved"}

        with patch.object(ti.workflow, "execute_activity", execute_activity), \
                patch.object(ti.workflow, "wait_condition", wait_condition), \
                patch.object(ti.workflow, "patched", return_value=True), \
                patch.object(ti.workflow, "now", return_value=datetime(2026, 1, 5, tzinfo=dt_timezone.utc)):
            asyncio.run(run.run(
                saved.id, saved.definition, {}, "schedule", execution.id, self.user.id))
        return shown, used


@override_settings(TEMPORAL_DISABLED=True)
class StepDetailsTests(HandoffCase):
    def _saved_trip(self):
        trip = Itinerary.objects.get(user=self.user)
        days = [timezone.localtime(day).date().isoformat() for day in (trip.start_date, trip.end_date)]
        return (trip.title, *days)

    def test_a_run_started_now_uses_details_written_as_parameters(self):
        said = self._handoff({"service": "travel", "action": "create_itinerary", "parameters": TRIP})

        self.assertEqual(said["status"], "success", said)
        self.assertEqual(self._saved_trip(), tuple(TRIP.values()))

    def test_a_scheduled_run_uses_details_written_as_parameters(self):
        said = self._handoff({"service": "travel", "action": "create_itinerary", "parameters": TRIP}, **DAILY)
        self.assertEqual(said["status"], "success", said)

        self._run_saved()

        self.assertEqual(self._saved_trip(), tuple(TRIP.values()))

    def test_an_approval_shows_the_details_that_then_run(self):
        self._handoff({"service": "gmail", "action": "send_email", "parameters": NOTE}, **DAILY)

        self.assertEqual(self._run_saved(), (
            [("gmail", "send_email", NOTE)], [("gmail", "send_email", NOTE)]))

    def test_a_step_without_a_service_gets_the_one_of_its_action(self):
        said = self._handoff({"action": "create_itinerary", "params": TRIP})

        self.assertEqual(said["status"], "success", said)
        self.assertEqual(self._saved_steps(), [{"service": "travel", "action": "create_itinerary", "params": TRIP}])

    def test_a_step_that_needs_no_details_may_say_so_under_either_name(self):
        for key in ("params", "parameters"):
            with self.subTest(key=key):
                said = self._handoff({"action": "view_itinerary", key: {}}, **DAILY)
                self.assertEqual(said["status"], "success", said)
                self.assertEqual(
                    UserWorkflow.objects.latest("id").definition["steps"],
                    [{"service": "travel", "action": "view_itinerary", "params": {}}])

    def _trip_and_its_beach_day(self, name):
        """A step that saves a trip, and one that adds to that trip by the id it gives back."""
        return (
            {"id": name, "action": "create_itinerary", "params": TRIP},
            {"action": "add_to_itinerary", "params": {
                "itinerary_id": "{{%s.itinerary_id}}" % name, "item_type": "activity", "title": "Beach",
                "start_datetime": "2026-12-28"}},
        )

    def test_a_step_uses_the_id_that_an_earlier_step_gives_back(self):
        for name in ("trip", 1):
            with self.subTest(name=name):
                said = self._handoff(*self._trip_and_its_beach_day(name))
                self.assertEqual(said["status"], "success", said)
                self.assertEqual(
                    ItineraryItem.objects.latest("id").itinerary_id, Itinerary.objects.latest("id").id)

    def test_a_scheduled_step_uses_the_id_that_an_earlier_step_gives_back(self):
        self._handoff(*self._trip_and_its_beach_day("trip"), **DAILY)
        self._run_saved()
        self.assertEqual(ItineraryItem.objects.get().itinerary_id, Itinerary.objects.get().id)

    def test_a_step_that_uses_a_field_nobody_gave_back_stops_and_names_the_real_ones(self):
        """An empty trip id would add the beach day to the newest trip, whichever that is."""
        for wrong in ("trip.id", "trip.itinerary.id"):
            with self.subTest(wrong=wrong):
                trip, beach = self._trip_and_its_beach_day("trip")
                beach["params"]["itinerary_id"] = "{{%s}}" % wrong
                said = self._handoff(trip, beach)
                self.assertIn(
                    f"Step 'trip' gave back no '{wrong[5:]}'. It gave back: end_date, itinerary_id, message, ",
                    said["message"])
                self.assertIn("(Already done, do not repeat: trip)", said["message"])
                self.assertFalse(ItineraryItem.objects.exists())

    def test_a_step_that_failed_or_was_skipped_still_reads_as_empty(self):
        said = self._handoff(
            {"id": "bad", "action": "create_itinerary", "on_error": "continue"},
            {"id": "skipped", "action": "create_itinerary", "params": TRIP, "condition": "trigger.go == 'yes'"},
            {"action": "create_itinerary", "params": {**TRIP, "title": "Coast {{bad.title}}{{skipped.title}}"}})
        self.assertEqual(said["status"], "success", said)
        self.assertEqual(Itinerary.objects.get().title, "Coast")

    def test_a_step_whose_approval_timed_out_still_reads_as_empty(self):
        """The workflow says to go on without an answer, so the next step must run."""
        self._handoff(
            {"id": "mail", "action": "send_email", "params": NOTE, "on_timeout": "continue"},
            {"action": "create_itinerary", "params": {**TRIP, "title": "Coast {{mail.message_id}}"}}, **DAILY)
        shown, used = self._run_saved(answered=False)
        self.assertEqual([action for _service, action, _params in shown], ["send_email"])
        self.assertEqual([action for _service, action, _params in used], ["create_itinerary"])
        self.assertEqual(Itinerary.objects.get().title, "Coast")

    def test_a_step_with_a_number_for_a_name_is_told_as_done(self):
        said = self._handoff(
            {"id": 1, "action": "create_itinerary", "params": TRIP}, {"id": 2, "action": "create_itinerary"})
        self.assertIn("title is needed. Nothing was saved. (Already done, do not repeat: 1)", said["message"])

    def test_an_option_number_without_a_list_is_still_refused(self):
        said = self._handoff({"action": "view_itinerary", "params": {"itinerary_id": "2"}})
        self.assertIn("I need a recent list of options", said["message"])

    def test_a_number_that_no_step_gave_back_is_still_an_option_number(self):
        for written in ("{{user_id}}", "{{ .user_id }}", "2{{skipped.id}}"):
            with self.subTest(written=written):
                said = self._handoff(
                    {"id": "skipped", "action": "view_itinerary", "condition": "trigger.go == 'yes'"},
                    {"action": "view_itinerary", "params": {"itinerary_id": written}})
                self.assertIn("I need a recent list of options", said["message"])

    def test_a_step_named_zero_gives_its_id_to_a_later_step(self):
        """Without its name the id reads as empty, and the beach day goes to the newest trip."""
        trip, beach = self._trip_and_its_beach_day(0)
        said = self._handoff(trip, {"id": "newest", "action": "create_itinerary", "params": TRIP}, beach)
        self.assertEqual(said["status"], "success", said)
        self.assertEqual(ItineraryItem.objects.get().itinerary_id, Itinerary.objects.earliest("id").id)

    def test_a_step_saved_long_ago_with_text_for_details_is_told_what_it_needs(self):
        said = async_to_sync(execute_workflow_step)(
            {"action": "create_itinerary", "params": json.dumps(TRIP)}, {"user_id": self.user.id})
        self.assertEqual(said["message"], "title is needed. Nothing was saved.")

    def test_a_demo_step_that_uses_a_field_nobody_gave_back_stops_too(self):
        self.addCleanup(reset_registry)
        with patch.dict("os.environ", {"KAZI_DEMO_MODE": "true"}):
            reset_registry()
            for field, status in (("title", "success"), ("absent", "error")):
                with self.subTest(field=field):
                    said = self._handoff(
                        {"id": "trip", "action": "create_itinerary", "params": TRIP},
                        {"action": "echo", "params": {"message": "{{trip.%s}}" % field}})
                    self.assertEqual(said["status"], status, said)
        self.assertIn("Step 'trip' gave back no 'absent'.", said["message"])

    def test_a_service_that_does_not_fit_the_action_is_still_refused(self):
        said = self._handoff({"service": "itinerary", "action": "create_itinerary", "params": TRIP})

        self.assertEqual(said["status"], "error")
        self.assertIn("Action 'create_itinerary' is not valid for service 'itinerary'.", said["message"])
        self.assertFalse(Itinerary.objects.exists())


@override_settings(TEMPORAL_DISABLED=True)
class RefusedHandoffTests(HandoffCase):
    """A workflow that would lose a detail is not saved, and the model is told why."""

    def _refused(self, reason, *steps):
        for extra in ({}, DAILY):
            with self.subTest(extra=extra):
                said = self._handoff(*steps, **extra)
                self.assertEqual(said["status"], "error")
                self.assertIn(reason, said["message"])
                self.assertFalse(UserWorkflow.objects.exists())

    def test_details_written_twice_are_not_half_dropped(self):
        self._refused(
            "Step 'create_itinerary' has both 'params' and 'parameters'.",
            {"action": "create_itinerary", "params": {"title": "Mombasa"}, "parameters": TRIP})

    def test_details_that_are_not_an_object_are_not_dropped(self):
        for key in ("params", "parameters"):
            with self.subTest(key=key):
                self._refused(
                    "The 'params' of step 'create_itinerary' must be an object.",
                    {"action": "create_itinerary", key: json.dumps(TRIP)})

    def test_empty_details_that_are_not_an_object_are_refused_too(self):
        for key in ("params", "parameters"):
            for empty in ([], "", 0, False):
                with self.subTest(key=key, empty=empty):
                    self._refused(
                        "The 'params' of step 'create_itinerary' must be an object.",
                        {"action": "create_itinerary", key: empty})

    def test_a_later_result_written_with_a_leading_dot_is_refused_too(self):
        self._refused(
            "Step 'between' uses the result of 'last', which has not run by then.",
            {**WEATHER, "id": "between", "params": {"city": "{{.last.city}}"}}, {**WEATHER, "id": "last"})

    def test_a_step_cannot_use_a_result_that_comes_later(self):
        """The first step loses its name to the last one, so the name in between means a step that has not run."""
        for uses in (
            {"params": {"city": "{{get_weather.city}}"}},
            {"params": {"city": "Nairobi", "notes": ["near {{ get_weather.city }}"]}},
            {"depends_on": ["get_weather"]},
            {"depends_on": "get_weather"},
            {"condition": "get_weather.status == 'success'"},
        ):
            with self.subTest(uses=uses):
                self._refused(
                    "Step 'between' uses the result of 'get_weather', which has not run by then.",
                    WEATHER, {**WEATHER, **uses, "id": "between"}, {**WEATHER, "id": "get_weather"})

    def test_a_step_cannot_use_its_own_result(self):
        self._refused(
            "Step 'look' uses the result of 'look', which has not run by then.",
            {**WEATHER, "id": "look", "params": {"city": "{{look.city}}"}})

    def test_a_result_that_comes_earlier_and_what_the_run_knows_are_accepted(self):
        said = self._handoff(
            WEATHER,
            {**WEATHER, "id": "next", "depends_on": ["get_weather"],
             "params": {"city": "{{get_weather.city}} " + " ".join("{{%s.city}}" % name for name in RUN_KNOWS)},
             "condition": "get_weather.status == 'success'"},
            *({**WEATHER, "id": name} for name in RUN_KNOWS),
            **DAILY)

        self.assertEqual(said["status"], "success", said)


class BuilderTests(HandoffCase):
    def test_a_draft_that_would_lose_a_detail_is_refused_before_the_person_approves(self):
        definition = {
            "workflow_name": "Weather", "workflow_description": "Two cities", "triggers": [],
            "steps": [
                {"id": "first", "service": "weather", "action": "get_weather", "params": {"city": "{{last.city}}"}},
                {"id": "last", "service": "weather", "action": "get_weather", "params": {"city": "Nairobi"}},
            ],
        }
        llm = MagicMock(extract_json=json.loads, generate_text=AsyncMock(return_value=json.dumps(
            {"assistant_message": "Here it is.", "workflow_definition": definition})))
        with patch.object(workflow_agent, "get_llm_client", return_value=llm):
            said = async_to_sync(workflow_agent.handle_workflow_message)(self.user.id, self.room.id, "two cities")

        self.assertEqual(said, (
            "Here it is.\n\nValidation issue: Step 'first' uses the result of 'last', which has not run by then. "
            "Put the step it needs before 'first', and give each step an 'id' of its own."))
        self.assertFalse(WorkflowDraft.objects.exists())


class ToolTextTests(SimpleTestCase):
    def test_the_model_is_told_the_key_that_the_run_reads(self):
        [tool] = [tool for tool in META_TOOL_DEFINITIONS if tool["name"] == "handoff_to_workflow"]
        text = tool["input_schema"]["properties"]["steps"]["description"]
        self.assertIn("'params'", text)
        self.assertNotIn("'parameters'", text)
        self.assertNotIn("'service', 'action'", text)
