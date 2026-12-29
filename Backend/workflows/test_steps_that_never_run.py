"""#554: a workflow with a step that can never run is refused before it is saved, with the reason.

Every test goes through the real handoff or the real builder. Only Temporal's own calls are replaced.
"""
import json
from unittest.mock import AsyncMock, MagicMock, patch

from asgiref.sync import async_to_sync
from django.test import override_settings

from chatbot.models import Reminder
from orchestration.connector_registry import discover_connectors, reset_registry
from orchestration.connectors.tts_connector import TTSConnector
from orchestration.tool_router import register_search_backend
from workflows import workflow_agent
from workflows.activity_executors import execute_workflow_step
from workflows.models import UserWorkflow, WorkflowDraft, WorkflowTrigger
from workflows.runtime import step_failure
from workflows.test_handoff_step_details import DAILY, NOTE, TRIP, WEATHER, HandoffCase

NOW = {}


@override_settings(TEMPORAL_DISABLED=True, PAYMENTS_ENABLED=False)
class RefusedStepsCase(HandoffCase):
    def setUp(self):
        reset_registry()  # which tools are set up is read once per process
        self.addCleanup(reset_registry)
        super().setUp()

    def _refused(self, reason, *steps, when=(NOW, DAILY)):
        for extra in when:
            with self.subTest(steps=steps, extra=extra):
                said = self._handoff(*steps, **extra)
                self.assertEqual(said["status"], "error", said)
                self.assertIn(reason, said["message"])
                self.assertFalse(UserWorkflow.objects.exists())
                self.assertFalse(WorkflowTrigger.objects.exists())


class ScheduledStepsTests(RefusedStepsCase):
    def _never(self, reason, *steps):
        self._refused(reason, *steps, when=(DAILY,))

    def test_a_service_that_does_not_fit_the_action(self):
        self._never(
            "Step 'create_itinerary' cannot be saved: "
            "Action 'create_itinerary' is not valid for service 'itinerary'.",
            {"service": "itinerary", "action": "create_itinerary", "params": TRIP})

    def test_a_tool_of_the_chat_that_cannot_be_a_step(self):
        for action in ("create_note", "save_contact", "load_skill", "delegate_task", "web_search", "no_such_tool"):
            self._never(
                f"Step 'odd' cannot be saved: Action '{action}' is not available as a workflow step.",
                {"id": "odd", "action": action, "params": {"title": "x"}})

    def test_a_telegram_action(self):
        self._never(
            "Action 'send_telegram_message' is not available as a workflow step.",
            {"action": "send_telegram_message", "params": {"chat_id": "1", "text": "hi"}})

    def test_a_step_without_an_action(self):
        self._never("Step 'look' cannot be saved: it has no 'action'.", {"id": "look", "params": {}})

    def test_an_action_that_is_not_set_up_here(self):
        self._never(
            "Step 'check_balance' cannot be saved: Action 'check_balance' is not set up on this install.",
            {"action": "check_balance", "params": {}})

    def test_search_with_nothing_behind_it(self):
        look = {"action": "search_info", "params": {"query": "news"}}
        self.addCleanup(register_search_backend, None)
        register_search_backend(None)
        self._never("Action 'search_info' is not set up on this install.", look)
        register_search_backend(AsyncMock())
        self.assertEqual(self._handoff(look, **DAILY)["status"], "success")

    def test_speech_without_a_key(self):
        speak = {"action": "generate_speech", "params": {"text": "hello"}}
        with patch.dict("os.environ", {"TTS_PROVIDER": "openai", "TTS_URL": ""}):
            with patch.object(TTSConnector, "get_credential", return_value=None):
                self._never("Action 'generate_speech' is not set up on this install.", speak)
            with patch.object(TTSConnector, "get_credential", return_value="fake-token"):
                self.assertEqual(self._handoff(speak, **DAILY)["status"], "success")

    def test_a_required_detail_that_is_missing_or_empty(self):
        for params in ({}, {"city": ""}, {"city": " \n"}, {"city": None}):
            self._never(
                "Step 'get_weather' cannot be saved: its 'params' need city.",
                {"action": "get_weather", "params": params})
        self._never("its 'params' need city.", {"action": "get_weather"})
        self._never("its 'params' need subject, text.", {"action": "send_email", "params": {"to": NOTE["to"]}})

    def test_a_good_step_before_it_does_not_hide_it(self):
        self._never(
            "Step 'note' cannot be saved: Action 'create_note' is not available as a workflow step.",
            WEATHER, {"id": "note", "action": "create_note", "params": {"title": "x"}})

    def test_steps_that_can_run_are_saved_and_scheduled(self):
        for step in (
            WEATHER,
            {"action": "weather", "params": {"city": "Nairobi"}},  # another name of the same action
            {"service": "Weather", "action": "get_weather", "params": {"city": "{{trigger.city}}"}},
            {"service": "mailgun", "action": "send_email", "params": NOTE},
            {"action": "check_quotas"},
        ):
            with self.subTest(step=step):
                said = self._handoff(step, **DAILY)
                self.assertEqual(said["status"], "success", said)
                self.assertEqual(
                    WorkflowTrigger.objects.latest("id").workflow_id, UserWorkflow.objects.latest("id").id)

    def test_a_connector_that_only_the_demo_has_can_be_a_step_there(self):
        echo = {"service": "echo", "action": "echo", "params": {"message": "hi"}}
        self._never("Action 'echo' is not available as a workflow step.", echo)
        self.addCleanup(reset_registry)
        with patch.dict("os.environ", {"KAZI_DEMO_MODE": "true"}):
            reset_registry()
            said = self._handoff(echo, **DAILY)
        self.assertEqual(said["status"], "success", said)


class EveryNewWorkflowTests(RefusedStepsCase):
    """What a run started now is told too, before its first step runs."""

    def test_a_step_that_is_not_an_object(self):
        for odd in ("get_weather", None, 3, ["get_weather"]):
            self._refused("Step 2 must be an object with an 'action' and its 'params'.", WEATHER, odd)

    def test_a_name_that_no_step_has(self):
        for uses in (
            {"params": {"city": "{{weather.city}}"}},
            {"params": {"city": "Nairobi", "notes": ["near {{ weather.city }}"]}},
            {"depends_on": ["weather"]},
            {"depends_on": "weather"},
            {"condition": "weather.status == 'success'"},
            {"idempotency_key_source": "weather.city"},
        ):
            self._refused(
                "Step 'next' uses 'weather', but no step has that name. The steps are: get_weather, next.",
                WEATHER, {**WEATHER, "id": "next", **uses})

    def test_a_blank_name_is_ignored_as_the_run_does(self):
        for blank in ("", " ", [""], [" "], []):
            for extra in (NOW, DAILY):
                with self.subTest(blank=blank, extra=extra):
                    self.assertEqual(self._handoff({**WEATHER, "depends_on": blank}, **extra)["status"], "success")

    def test_true_and_false_without_a_capital_letter(self):
        for word in ("true", "false"):
            self._refused(
                f"Step 'next' uses '{word}', but no step has that name. The steps are: get_weather, next. "
                "Write True and False with a capital letter.",
                WEATHER, {**WEATHER, "id": "next", "condition": f"get_weather.rain == {word}"})

    def test_a_key_from_the_run_that_the_run_would_not_find(self):
        for source in (".execution", "execution.", "execution.id"):
            self._refused(
                "Step 'get_weather' uses 'execution', but no step has that name.",
                {**WEATHER, "idempotency_key_source": source})

    def test_an_idempotency_key_from_a_later_step_or_from_itself(self):
        for source in ("last.city", "last", ".last.city", " last.city "):
            self._refused(
                "Step 'first' uses the result of 'last', which has not run by then.",
                {**WEATHER, "id": "first", "idempotency_key_source": source}, {**WEATHER, "id": "last"})
        self._refused(
            "Step 'first' uses the result of 'first', which has not run by then.",
            {**WEATHER, "id": "first", "idempotency_key_source": "first.city"})

    def test_an_idempotency_key_from_an_earlier_step_or_from_the_run(self):
        for source in ("get_weather.city", "workflow", "workflow.id", "trigger", "trigger.id", "execution",
                       "execution_id", "", None):
            with self.subTest(source=source):
                said = self._handoff(
                    WEATHER, {**WEATHER, "id": "next", "idempotency_key_source": source}, **DAILY)
                self.assertEqual(said["status"], "success", said)

    def test_a_condition_that_cannot_be_read(self):
        for condition in ("get_weather.temp > 20 && True", "len(get_weather.city) > 1", " ", True, False, 1, {}):
            self._refused(
                "The 'condition' of step 'next' cannot be read. Write it as text that only compares values",
                WEATHER, {**WEATHER, "id": "next", "condition": condition})

    def test_a_condition_that_can_be_read(self):
        for condition in ("get_weather.temp > 20 and not trigger.quiet", "get_weather['city'] in ['a', 'b']",
                          "get_weather.temp != null", "trigger.email == None", "", None):
            with self.subTest(condition=condition):
                said = self._handoff(WEATHER, {**WEATHER, "id": "next", "condition": condition}, **DAILY)
                self.assertEqual(said["status"], "success", said)


class SavedWorkflowTests(RefusedStepsCase):
    def test_a_step_runs_the_action_it_names_whatever_its_details_say(self):
        for action in ("get_weather", "echo"):  # one from the catalog, one that only the registry has
            tool = MagicMock(execute=AsyncMock(return_value={"status": "success"}))
            with self.subTest(action=action), patch(
                    "orchestration.connector_registry.discover_connectors", return_value={action: tool}):
                async_to_sync(execute_workflow_step)(
                    {"action": action, "params": {"city": "Nairobi", "action": "other"}}, {"user_id": self.user.id})
                self.assertEqual(tool.execute.await_args.args[0]["action"], action)

    def test_a_saved_step_that_uses_a_name_no_step_has_still_runs_with_nothing_there(self):
        weather = MagicMock(execute=AsyncMock(return_value={"status": "success"}))
        with patch("orchestration.connector_registry.discover_connectors", return_value={"get_weather": weather}):
            said = async_to_sync(execute_workflow_step)(
                {**WEATHER, "params": {"city": "{{nobody.city}}", "near": "by {{nobody.city}}"}},
                {"user_id": self.user.id})

        self.assertEqual(said["status"], "success", said)
        given = weather.execute.await_args.args[0]
        self.assertEqual((given["city"], given["near"]), (None, "by "))


class BuilderTests(RefusedStepsCase):
    def _definition(self, *steps):
        return {
            "workflow_name": "Look", "workflow_description": "Look", "triggers": [{"trigger_type": "manual"}],
            "steps": list(steps),
        }

    def _drafted(self, step):
        """What the person reads when the model drafts a workflow with this one step."""
        llm = MagicMock(extract_json=json.loads, generate_text=AsyncMock(return_value=json.dumps(
            {"assistant_message": "Here it is.", "workflow_definition": self._definition(step)})))
        with patch.object(workflow_agent, "get_llm_client", return_value=llm):
            return async_to_sync(workflow_agent.handle_workflow_message)(self.user.id, self.room.id, "look")

    def test_a_draft_that_uses_a_name_no_step_has_is_refused_before_the_person_approves(self):
        said = self._drafted({"service": "weather", **WEATHER, "id": "a", "condition": "b.status == 'success'"})

        self.assertEqual(said, (
            "Here it is.\n\nValidation issue: Step 'a' uses 'b', but no step has that name. The steps are: a."))
        self.assertFalse(WorkflowDraft.objects.exists())

    def test_a_draft_with_a_step_that_cannot_run_is_refused_before_the_person_approves(self):
        said = self._drafted({
            "id": "tell", "service": "telegram", "action": "send_telegram_message",
            "params": {"chat_id": "1", "message": "hi"}})

        self.assertEqual(said, (
            "Here it is.\n\nValidation issue: Step 'tell' cannot be saved: "
            "Action 'send_telegram_message' is not available as a workflow step."))
        self.assertFalse(WorkflowDraft.objects.exists())

    def test_a_refused_change_says_that_the_earlier_draft_is_still_the_one_to_approve(self):
        kept = "Your earlier draft has not changed: 'approve' creates that one."
        good = {"service": "weather", **WEATHER, "id": "a"}
        telegram = {"id": "tell", "service": "telegram", "action": "send_telegram_message",
                    "params": {"chat_id": "1", "message": "hi"}}
        self.assertNotIn(kept, self._drafted(telegram))
        self._drafted(good)
        for refused in ({**good, "condition": "b.status == 'success'"}, telegram):
            with self.subTest(refused=refused):
                self.assertIn(kept, self._drafted(refused))
                self.assertEqual(WorkflowDraft.objects.get().definition["steps"], [good])

    def test_a_draft_that_can_run_is_offered_for_approval(self):
        said = self._drafted({"service": "weather", **WEATHER, "id": "a"})

        self.assertIn("Reply 'approve' to create it", said)
        self.assertEqual(WorkflowDraft.objects.get().status, "awaiting_confirmation")

    def test_a_draft_whose_step_is_no_longer_set_up_is_not_created_on_approve(self):
        draft = WorkflowDraft.objects.create(
            user=self.user, room=self.room, status="awaiting_confirmation",
            definition=self._definition({"service": "payments", "action": "check_balance", "params": {}}))

        said = async_to_sync(workflow_agent.handle_workflow_message)(self.user.id, self.room.id, "approve")

        self.assertEqual(
            said, "Step 'check_balance' cannot be saved: Action 'check_balance' is not set up on this install.")
        self.assertFalse(UserWorkflow.objects.exists())
        draft.refresh_from_db()
        self.assertEqual(draft.status, "awaiting_confirmation")


class QuestionTests(RefusedStepsCase):
    def test_a_demo_connector_that_only_asked_did_not_work_either(self):
        self.addCleanup(reset_registry)
        asks = {"status": "needs_clarification", "message": "Which one?"}
        with patch.dict("os.environ", {"KAZI_DEMO_MODE": "true"}):
            reset_registry()
            echo = discover_connectors()["echo"]
            with patch.object(type(echo), "execute", AsyncMock(return_value=asks)):
                result = async_to_sync(execute_workflow_step)(
                    {"id": "e", "service": "echo", "action": "echo", "params": {"message": "hi"}},
                    {"user_id": self.user.id, "room_id": self.room.id})
        self.assertEqual(step_failure(result), "Which one?")

    def test_a_step_that_only_asked_something_back_did_not_work(self):
        for time, asked in ((None, "When should I remind you?"), ("whenever", "Could you clarify the time?")):
            step = {"id": "remind", "service": "reminder", "action": "set_reminder", "params": {"content": "Pay rent", "time": time}}
            with self.subTest(time=time), patch("orchestration.llm_client.get_llm_client", side_effect=RuntimeError):
                result = async_to_sync(execute_workflow_step)(step, {"user_id": self.user.id, "room_id": self.room.id})
                self.assertEqual(result["status"], "error", result)
                self.assertIn(asked, step_failure(result))
                self.assertFalse(Reminder.objects.exists())
