"""#523: a step that returns an error stops the run, unless it says ``on_error: continue``.

The real run code is driven; only Temporal's own calls and the connector are replaced.
"""
import asyncio
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

from asgiref.sync import async_to_sync
from django.test import SimpleTestCase, override_settings
from temporalio.exceptions import FailureError

from orchestration import agent_loop, workflow_planner
from workflows import temporal_integration as ti

REFUSED = {"status": "error", "error": "Mailgun is not configured.", "receipt": {"id": 31}}
SENT = {"status": "success", "message": "done", "receipt": {"id": 32}}


def _steps(on_error=None):
    first = {"id": "send", "service": "weather", "action": "get_weather", "params": {"city": "Nairobi"}}
    if on_error:
        first["on_error"] = on_error
    return [first, {**first, "id": "after", "on_error": "stop"}]


class TemporalRunTests(SimpleTestCase):
    def _run(self, results, on_error=None, patched=True):
        self.ran, self.records = [], []

        async def execute_activity(activity, args=None, **_options):
            if activity is ti.update_execution_record:
                self.records.append({"status": args[1], "result": args[2], "error": args[3], **args[4]})
            elif activity is ti.run_step_activity:
                self.ran.append(args[0]["id"])
                return dict(results[args[0]["id"]])
            return None

        definition = {"workflow_name": "Weekly note", "steps": _steps(on_error)}
        with patch.object(ti.workflow, "execute_activity", execute_activity), \
                patch.object(ti.workflow, "patched", return_value=patched), \
                patch.object(ti.workflow, "now", return_value=datetime(2026, 1, 5, tzinfo=timezone.utc)):
            try:
                asyncio.run(ti.DynamicUserWorkflow().run(1, definition, {}, "schedule", 9, 3))
            except Exception as exc:
                return exc
        return None

    def test_a_returned_error_ends_the_run_as_failed(self):
        error = self._run({"send": REFUSED, "after": SENT})

        self.assertEqual(self.ran, ["send"])
        last = self.records[-1]
        self.assertEqual((last["status"], last["error"]), ("failed", "Mailgun is not configured."))
        self.assertEqual(last["failure_summary"], "send failed: Mailgun is not configured.")
        self.assertEqual(last["receipt_ids"], [31])
        self.assertEqual(last["result"]["send"]["error"], "Mailgun is not configured.")
        self.assertNotIn("send", [record.get("last_completed_step") for record in self.records])
        self.assertIsInstance(error, FailureError)
        self.assertTrue(error.non_retryable)

    def test_on_error_continue_goes_on_and_keeps_the_error(self):
        self.assertIsNone(self._run({"send": REFUSED, "after": SENT}, on_error="continue"))

        self.assertEqual(self.ran, ["send", "after"])
        last = self.records[-1]
        self.assertEqual(last["status"], "completed")
        self.assertEqual(last["result"]["send"], REFUSED)
        self.assertEqual(last["receipt_ids"], [31, 32])

    def test_the_receipt_of_a_failed_step_is_on_the_page_before_the_next_step_ends(self):
        self._run({"send": REFUSED, "after": SENT}, on_error="continue")
        went_on = next(record for record in self.records if record.get("failure_summary"))
        self.assertEqual((went_on["status"], went_on.get("receipt_ids")), ("running", [31]))

    def test_a_run_that_already_went_past_the_error_replays_as_it_ran(self):
        """Temporal compares a replay with the recorded history; another path breaks the run."""
        self.assertIsNone(self._run({"send": REFUSED, "after": SENT}, patched=False))
        self.assertEqual(self.ran, ["send", "after"])

    def test_steps_that_succeed_complete_the_run(self):
        self.assertIsNone(self._run({"send": SENT, "after": SENT}))
        self.assertEqual(self.records[-1]["status"], "completed")
        self.assertEqual([r["last_completed_step"] for r in self.records if r.get("last_completed_step")],
                         ["send", "after"])


@override_settings(TEMPORAL_DISABLED=True)
@patch.object(agent_loop, "user_has_room_access", AsyncMock(return_value=True))
class InlineRunTests(SimpleTestCase):
    """What the chat model is told, through the real handoff."""

    def _handoff(self, results, on_error=None):
        self.ran = []

        async def step(step, _context):
            self.ran.append(step["id"])
            if isinstance(results[step["id"]], Exception):
                raise results[step["id"]]
            return dict(results[step["id"]])

        with patch("workflows.activity_executors.execute_workflow_step", step), \
                patch.object(workflow_planner, "_create_adhoc_workflow",
                             AsyncMock(return_value=(MagicMock(id=7), False))):
            return async_to_sync(agent_loop._create_workflow_handoff)(
                {"description": "Send the note", "steps": _steps(on_error)}, {"user_id": 1, "room_id": 2})

    def test_a_returned_error_stops_the_run_and_is_told(self):
        said = self._handoff({"send": REFUSED, "after": SENT})
        self.assertEqual(self.ran, ["send"])
        self.assertEqual(said, {
            "status": "error",
            "message": "Failed to create workflow: Step 'send' failed: Mailgun is not configured.",
        })

    def test_the_steps_that_are_done_are_named_so_they_are_not_sent_again(self):
        said = self._handoff({"send": SENT, "after": REFUSED})
        self.assertEqual(said["message"], (
            "Failed to create workflow: Step 'after' failed: Mailgun is not configured. "
            "(Already done, do not repeat: send)"))

    def test_a_step_that_raises_names_them_too(self):
        said = self._handoff({"send": SENT, "after": RuntimeError("No route to host")})
        self.assertEqual(said["message"], (
            "Failed to create workflow: No route to host (Already done, do not repeat: send)"))

    def test_a_second_step_of_the_same_kind_does_not_hide_that_the_first_is_done(self):
        step = {"service": "weather", "action": "get_weather", "params": {"city": "Nairobi"}}
        create = AsyncMock(return_value=(MagicMock(id=7), False))
        with patch("workflows.activity_executors.execute_workflow_step", AsyncMock(side_effect=[SENT, REFUSED])), \
                patch.object(workflow_planner, "_create_adhoc_workflow", create):
            said = async_to_sync(agent_loop._create_workflow_handoff)(
                {"description": "Send two notes", "steps": [step, step]}, {"user_id": 1, "room_id": 2})

        self.assertEqual(said["message"], (
            "Failed to create workflow: Step 'get_weather_2' failed: Mailgun is not configured. "
            "(Already done, do not repeat: get_weather)"))
        # The saved definition is the one a durable run reads.
        self.assertEqual([saved.get("id") for saved in create.await_args.args[2]["steps"]], [None, "get_weather_2"])

    def test_on_error_continue_goes_on(self):
        said = self._handoff({"send": REFUSED, "after": SENT}, on_error="continue")
        self.assertEqual((self.ran, said["status"]), (["send", "after"], "success"))


@override_settings(TEMPORAL_DISABLED=False)
@patch.object(agent_loop, "user_has_room_access", AsyncMock(return_value=True))
class FailedRunIsToldTests(SimpleTestCase):
    def test_a_run_that_failed_at_once_is_not_reported_as_started(self):
        failed = MagicMock(id=5, status="failed", result={"send": SENT, "after": REFUSED},
                           error_message="Mailgun is not configured.")
        with patch.object(workflow_planner, "_create_adhoc_workflow", AsyncMock(return_value=(MagicMock(id=7), False))), \
                patch.object(workflow_planner, "start_workflow_execution", AsyncMock(return_value=failed)), \
                patch.object(workflow_planner, "_wait_for_execution", AsyncMock(return_value=failed)):
            said = async_to_sync(agent_loop._create_workflow_handoff)(
                {"description": "Send the note", "steps": _steps()}, {"user_id": 1, "room_id": 2})
        self.assertEqual(said, {
            "status": "error",
            "message": "The workflow failed: Mailgun is not configured. (Already done, do not repeat: send)",
        })

    def _told_after_the_approval(self, answer):
        """The real run up to the approval of the second step, then what the chat model is told about it."""
        run, records = ti.DynamicUserWorkflow(), []
        steps = _steps()
        steps[1]["requires_approval"] = True

        async def execute_activity(activity, args=None, **_options):
            if activity is ti.update_execution_record:
                records.append(args)
            return dict(SENT) if activity is ti.run_step_activity else None

        async def wait_condition(_condition, timeout=None):
            if answer is None:
                raise asyncio.TimeoutError
            run._approval_response = answer

        with patch.object(ti.workflow, "execute_activity", execute_activity), \
                patch.object(ti.workflow, "wait_condition", wait_condition), \
                patch.object(ti.workflow, "patched", return_value=True), \
                patch.object(ti.workflow, "now", return_value=datetime(2026, 1, 5, tzinfo=timezone.utc)):
            asyncio.run(run.run(1, {"workflow_name": "Weekly note", "steps": steps}, {}, "manual", 9, 3))
        ended = MagicMock(id=5, status=records[-1][1], result=records[-1][2], error_message=records[-1][3])
        self.assertIn("after", ended.result)
        with patch.object(workflow_planner, "_create_adhoc_workflow", AsyncMock(return_value=(MagicMock(id=7), False))), \
                patch.object(workflow_planner, "start_workflow_execution", AsyncMock(return_value=ended)), \
                patch.object(workflow_planner, "_wait_for_execution", AsyncMock(return_value=ended)):
            return async_to_sync(agent_loop._create_workflow_handoff)(
                {"description": "Send the note", "steps": _steps()}, {"user_id": 1, "room_id": 2})["message"]

    def test_a_step_whose_approval_was_rejected_is_not_told_as_done(self):
        self.assertEqual(
            self._told_after_the_approval({"decision": "rejected"}),
            "The workflow cancelled: Approval rejected for after (Already done, do not repeat: send)")

    def test_a_step_whose_approval_timed_out_is_not_told_as_done(self):
        self.assertEqual(
            self._told_after_the_approval(None),
            "The workflow cancelled: Approval timed out (Already done, do not repeat: send)")
