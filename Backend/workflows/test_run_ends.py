"""A run Kazi records as failed must also end in Temporal.

Temporal fails a run only for its own error types (``FailureError``). Any other
exception is taken for a worker fault and retried without end, and a schedule
that skips overlapping runs then never starts another one.
"""
import asyncio
from datetime import datetime, timezone
from unittest.mock import patch

from django.test import SimpleTestCase
from temporalio.exceptions import ActivityError, FailureError, RetryState

from workflows import temporal_integration as ti

DEFINITION = {
    "workflow_name": "Weekly note",
    "steps": [{
        "id": "send",
        "service": "gmail",
        "action": "send_email",
        "params": {"to": "example@example.com"},
        "requires_approval": True,
        "on_timeout": "fail",
    }],
}


class RunEndsTests(SimpleTestCase):
    def _run(self, wait_condition, step_result=None):
        """Run the real workflow code; only Temporal's own calls are replaced."""
        self.statuses = []
        self.notified = []

        async def execute_activity(activity, args=None, **_options):
            if activity is ti.update_execution_record:
                self.statuses.append(args[1])
            elif activity is ti.notify_workflow_event:
                self.notified.append(args[1])
            elif activity is ti.create_approval_record:
                return 5
            elif activity is ti.run_step_activity:
                raise step_result
            return None

        with patch.object(ti.workflow, "execute_activity", execute_activity), \
                patch.object(ti.workflow, "wait_condition", wait_condition), \
                patch.object(ti.workflow, "now", return_value=datetime(2026, 1, 5, tzinfo=timezone.utc)):
            run = ti.DynamicUserWorkflow()
            self.workflow = run
            with self.assertRaises(Exception) as caught:
                asyncio.run(run.run(1, DEFINITION, {}, "schedule", 9, 3))
        return caught.exception

    def test_a_run_that_fails_on_an_approval_timeout_ends_in_temporal(self):
        async def nobody_answers(_condition, timeout=None):
            raise asyncio.TimeoutError()

        error = self._run(nobody_answers)

        self.assertEqual(self.statuses[-1], "failed")
        self.assertEqual(self.notified, ["workflow.approval", "workflow.failed"])
        self.assertIsInstance(error, FailureError)
        self.assertEqual(str(error), "RuntimeError: Approval timed out")
        self.assertTrue(error.non_retryable)

    def test_a_failed_steps_own_error_reaches_temporal_unchanged(self):
        async def approved(_condition, timeout=None):
            self.workflow.record_approval_decision({"approval_id": 5, "decision": "approved"})

        failed = ActivityError(
            "the step failed", scheduled_event_id=1, started_event_id=2, identity="worker",
            activity_type="run_step_activity", activity_id="1", retry_state=RetryState.MAXIMUM_ATTEMPTS_REACHED,
        )
        self.assertIs(self._run(approved, failed), failed)
        self.assertEqual(self.statuses[-1], "failed")
