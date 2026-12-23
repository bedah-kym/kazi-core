"""A workflow made in chat starts only for someone who is still in the room."""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from django.core.cache import caches
from django.test import TestCase, override_settings
from django.utils import timezone

from chatbot.models import Chatroom, Member
from chatbot.test_access_cache_outage import redis_is_down
from orchestration.agent_loop import _create_workflow_handoff
from workflows.models import DeferredWorkflowExecution, UserWorkflow, WorkflowExecution
from workflows.tasks import replay_deferred_workflows

REFUSED = {"status": "error", "message": "Room access check failed for this request."}
STEP = {"id": "look", "service": "weather", "action": "get_weather", "params": {"city": "Nairobi"}}


class RoomCase(TestCase):
    def setUp(self):
        caches["default"].clear()
        self.addCleanup(caches["default"].clear)
        self.user = get_user_model().objects.create_user(username="starter", password="fake-token")  # nosec B106
        self.member, _ = Member.objects.get_or_create(User=self.user)
        self.room = Chatroom.objects.create()
        self.room.participants.add(self.member)


@override_settings(TEMPORAL_DISABLED=True)
class StartFromChatTests(RoomCase):
    def _start(self, **extra):
        """What the model is told, and how many steps ran."""
        step = AsyncMock(return_value={"status": "success"})
        with patch("workflows.activity_executors.execute_workflow_step", step), \
                patch("workflows.creation.create_schedule_for_trigger", AsyncMock()):
            said = async_to_sync(_create_workflow_handoff)(
                {"description": "Look", "steps": [STEP], **extra},
                {"user_id": self.user.id, "room_id": self.room.id})
        return said, step.await_count

    def test_a_member_starts_one(self):
        said, steps = self._start()
        self.assertEqual((said["status"], steps, UserWorkflow.objects.count()), ("success", 1, 1))

    def test_someone_who_left_starts_and_schedules_nothing(self):
        self.room.participants.remove(self.member)
        caches["default"].clear()
        for extra in ({}, {"trigger_type": "schedule", "schedule": "0 9 * * *", "timezone": "Africa/Nairobi"}):
            with self.subTest(extra):
                self.assertEqual(self._start(**extra), (REFUSED, 0))
        self.assertEqual(UserWorkflow.objects.count(), 0)

    def test_nothing_starts_while_the_cache_is_down(self):
        with redis_is_down(), self.assertLogs("orchestration.security_policy", "WARNING"):
            self.assertEqual(self._start(), (REFUSED, 0))
        self.assertEqual(UserWorkflow.objects.count(), 0)


class QueuedStartTests(RoomCase):
    def setUp(self):
        super().setUp()
        self.workflow = UserWorkflow.objects.create(
            user=self.user, name="Look", description="", definition={"steps": [STEP]}, status="active")
        self.queued = DeferredWorkflowExecution.objects.create(
            workflow=self.workflow, user=self.user, room_id=self.room.id, status="queued", trigger_data={})
        execution = WorkflowExecution.objects.create(
            workflow=self.workflow, temporal_workflow_id="wf-queued", trigger_type="manual", trigger_data={},
            status="running")
        starter = patch("workflows.tasks.start_workflow_execution", AsyncMock(return_value=execution))
        self.start = starter.start()
        self.addCleanup(starter.stop)

    def test_it_starts_for_a_member(self):
        self.assertEqual(replay_deferred_workflows()["started"], 1)
        self.start.assert_awaited_once()

    def test_it_waits_when_the_person_left_the_room(self):
        self.room.participants.remove(self.member)
        caches["default"].clear()
        # "skipped" counts a stop of the whole queue, which one person's room must not cause.
        self.assertEqual(replay_deferred_workflows(), {"processed": 1, "started": 0, "failed": 1, "skipped": 0})
        self.start.assert_not_awaited()
        self.queued.refresh_from_db()
        self.assertEqual((self.queued.status, self.queued.attempts, self.queued.last_error), (
            "queued", 1, "You are no longer in the room this workflow was started from."))

    def test_a_dead_cache_does_not_use_up_its_attempts(self):
        with redis_is_down(), self.assertLogs("orchestration.security_policy", "WARNING"):
            self.assertEqual(replay_deferred_workflows(), {"processed": 1, "started": 0, "failed": 0, "skipped": 1})
        self.start.assert_not_awaited()
        self.queued.refresh_from_db()
        self.assertEqual((self.queued.status, self.queued.attempts, self.queued.last_error), ("queued", 0, None))
        self.assertGreater(self.queued.next_attempt_at, timezone.now())
