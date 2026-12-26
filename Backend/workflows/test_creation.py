"""Tests for the one workflow creation service (issue #222)."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from django.test import TestCase

from workflows.models import UserWorkflow, WorkflowTrigger
from workflows.test_handoff_step_details import set_up_here

User = get_user_model()


def _definition(**trigger_overrides):
    trigger = {
        "trigger_type": "schedule",
        "cron": "0 9 * * *",
        "timezone": "Africa/Nairobi",
    }
    trigger.update(trigger_overrides)
    return {
        "workflow_name": "Morning check",
        "workflow_description": "Check the weather",
        "triggers": [trigger],
        "steps": [
            {"id": "s1", "service": "weather", "action": "get_weather", "params": {"city": "Nairobi"}},
        ],
    }


class CreateWorkflowWithTriggersTests(TestCase):
    def setUp(self):
        set_up_here(self, "get_weather")
        self.user = User.objects.create_user(
            username="wf-owner", email="example@example.com",
            password="fake-token",  # nosec B106 — test fixture — fake credential
        )

    @patch("workflows.creation.create_schedule_for_trigger", new_callable=AsyncMock)
    def test_schedule_creates_workflow_and_trigger(self, mock_schedule):
        from workflows.creation import create_workflow_with_triggers

        workflow, triggers = async_to_sync(create_workflow_with_triggers)(
            user_id=self.user.id, room_id=None, definition=_definition(),
        )

        self.assertEqual(UserWorkflow.objects.count(), 1)
        self.assertEqual(WorkflowTrigger.objects.count(), 1)
        trigger = triggers[0]
        self.assertEqual(trigger.workflow_id, workflow.id)
        self.assertEqual(trigger.schedule_cron, "0 9 * * *")
        self.assertEqual(trigger.schedule_timezone, "Africa/Nairobi")
        mock_schedule.assert_awaited_once()

    @patch("workflows.creation.create_schedule_for_trigger", new_callable=AsyncMock)
    def test_steps_that_share_a_name_are_saved_with_their_own(self, _schedule):
        from workflows.creation import create_workflow_with_triggers

        step = {"service": "weather", "action": "get_weather", "params": {"city": "Nairobi"}}
        async_to_sync(create_workflow_with_triggers)(
            user_id=self.user.id, room_id=None,
            definition={**_definition(), "steps": [step, step, {**step, "id": "get_weather_2"}, step]},
        )

        self.assertEqual(
            [saved.get("id") for saved in UserWorkflow.objects.get().definition["steps"]],
            [None, "get_weather_3", "get_weather_2", "get_weather_4"],
        )

    @patch("workflows.creation.create_schedule_for_trigger", new_callable=AsyncMock)
    def test_a_name_that_was_chosen_stays_with_its_step(self, _schedule):
        from workflows.creation import create_workflow_with_triggers

        step = {"service": "weather", "action": "get_weather", "params": {"city": "Nairobi"}}
        async_to_sync(create_workflow_with_triggers)(
            user_id=self.user.id, room_id=None,
            definition={**_definition(), "steps": [step, {**step, "id": "get_weather"}]},
        )

        self.assertEqual(
            [saved.get("id") for saved in UserWorkflow.objects.get().definition["steps"]],
            ["get_weather_2", "get_weather"],
        )

    @patch("workflows.creation.create_schedule_for_trigger", new_callable=AsyncMock)
    def test_schedule_registration_failure_marks_workflow_failed(self, mock_schedule):
        from workflows.creation import (
            WorkflowCreationError,
            create_workflow_with_triggers,
        )

        mock_schedule.side_effect = RuntimeError("temporal down")

        with self.assertRaises(WorkflowCreationError):
            async_to_sync(create_workflow_with_triggers)(
                user_id=self.user.id, room_id=None, definition=_definition(),
            )

        workflow = UserWorkflow.objects.get()
        self.assertEqual(workflow.status, "failed")
        self.assertEqual(WorkflowTrigger.objects.count(), 1)

    def test_schedule_without_cron_writes_nothing(self):
        from workflows.creation import (
            WorkflowCreationError,
            create_workflow_with_triggers,
        )

        with self.assertRaises(WorkflowCreationError):
            async_to_sync(create_workflow_with_triggers)(
                user_id=self.user.id, room_id=None, definition=_definition(cron=""),
            )

        self.assertEqual(UserWorkflow.objects.count(), 0)
        self.assertEqual(WorkflowTrigger.objects.count(), 0)

    def test_malformed_cron_writes_nothing(self):
        from workflows.creation import (
            WorkflowCreationError,
            create_workflow_with_triggers,
        )

        with self.assertRaises(WorkflowCreationError):
            async_to_sync(create_workflow_with_triggers)(
                user_id=self.user.id, room_id=None,
                definition=_definition(cron="0 9 * *"),
            )

        self.assertEqual(UserWorkflow.objects.count(), 0)
        self.assertEqual(WorkflowTrigger.objects.count(), 0)

    @patch("workflows.creation.create_schedule_for_trigger", new_callable=AsyncMock)
    def test_cron_that_is_not_a_schedule_writes_nothing(self, mock_schedule):
        from workflows.creation import (
            WorkflowCreationError,
            create_workflow_with_triggers,
        )

        for cron in ("foo foo foo foo foo", "61 * * * *", "0 25 * * *", "0 9 * 13 *"):
            with self.subTest(cron=cron):
                with self.assertRaises(WorkflowCreationError):
                    async_to_sync(create_workflow_with_triggers)(
                        user_id=self.user.id, room_id=None,
                        definition=_definition(cron=cron),
                    )

        self.assertEqual(UserWorkflow.objects.count(), 0)
        self.assertEqual(WorkflowTrigger.objects.count(), 0)
        mock_schedule.assert_not_awaited()

    @patch("workflows.creation.create_schedule_for_trigger", new_callable=AsyncMock)
    def test_timezone_that_is_not_an_iana_name_writes_nothing(self, mock_schedule):
        from workflows.creation import (
            WorkflowCreationError,
            create_workflow_with_triggers,
        )

        for timezone in ("EAT", "Nairobi time", "../etc/passwd", "x" * 51):
            with self.subTest(timezone=timezone):
                with self.assertRaises(WorkflowCreationError):
                    async_to_sync(create_workflow_with_triggers)(
                        user_id=self.user.id, room_id=None,
                        definition=_definition(timezone=timezone),
                    )

        self.assertEqual(UserWorkflow.objects.count(), 0)
        self.assertEqual(WorkflowTrigger.objects.count(), 0)
        mock_schedule.assert_not_awaited()

    @patch("workflows.creation.create_schedule_for_trigger", new_callable=AsyncMock)
    def test_cron_with_names_ranges_and_steps_is_still_accepted(self, mock_schedule):
        from workflows.creation import create_workflow_with_triggers

        for index, cron in enumerate(("0 9 * * MON-FRI", "*/15 8-17 * * *", "0 9 1 JAN *")):
            with self.subTest(cron=cron):
                _, triggers = async_to_sync(create_workflow_with_triggers)(
                    user_id=self.user.id, room_id=None,
                    definition=_definition(cron=cron),
                )
                self.assertEqual(triggers[0].schedule_cron, cron)
                self.assertEqual(mock_schedule.await_count, index + 1)

    def test_webhook_without_event_writes_nothing(self):
        from workflows.creation import (
            WorkflowCreationError,
            create_workflow_with_triggers,
        )

        with self.assertRaises(WorkflowCreationError):
            async_to_sync(create_workflow_with_triggers)(
                user_id=self.user.id, room_id=None,
                definition=_definition(trigger_type="webhook", service="calendly"),
            )

        self.assertEqual(UserWorkflow.objects.count(), 0)
        self.assertEqual(WorkflowTrigger.objects.count(), 0)

    @patch("workflows.creation.delete_trigger_schedule", new_callable=AsyncMock)
    @patch("workflows.creation.create_schedule_for_trigger", new_callable=AsyncMock)
    def test_later_schedule_failure_removes_the_earlier_schedule(
        self, mock_schedule, mock_delete,
    ):
        from workflows.creation import (
            WorkflowCreationError,
            create_workflow_with_triggers,
        )

        mock_schedule.side_effect = [None, RuntimeError("temporal down")]
        definition = {
            "workflow_name": "Two schedules",
            "workflow_description": "",
            "triggers": [
                {"trigger_type": "schedule", "cron": "0 9 * * *", "timezone": "UTC"},
                {"trigger_type": "schedule", "cron": "0 18 * * *", "timezone": "UTC"},
            ],
            "steps": [
                {"id": "s1", "service": "weather", "action": "get_weather", "params": {"city": "Nairobi"}},
            ],
        }

        with self.assertRaises(WorkflowCreationError):
            async_to_sync(create_workflow_with_triggers)(
                user_id=self.user.id, room_id=None, definition=definition,
            )

        workflow = UserWorkflow.objects.get()
        self.assertEqual(workflow.status, "failed")
        self.assertEqual(WorkflowTrigger.objects.count(), 2)
        mock_delete.assert_awaited_once()

    def test_describe_schedule_matches_row(self):
        from workflows.creation import describe_schedule

        trigger = SimpleNamespace(
            schedule_cron="0 9 * * *", schedule_timezone="Africa/Nairobi",
        )
        self.assertEqual(
            describe_schedule(trigger),
            "cron `0 9 * * *`, timezone Africa/Nairobi",
        )
