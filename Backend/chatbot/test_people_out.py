"""What Kazi does for a person in a room ends with their place in it (#608).

The rows, the signal, the turn runner and the sockets are real. Only the model
and the tools are faked, below everything that is tested here.
"""
import asyncio
import threading
import time
from contextlib import ExitStack
from datetime import timedelta
from unittest import skipUnless
from unittest.mock import patch

from asgiref.sync import sync_to_async
from channels.routing import URLRouter
from channels.testing import WebsocketCommunicator
from django.db import DatabaseError, connection, transaction
from django.test import override_settings
from django.utils import timezone

import chatbot.routing
from chatbot import tasks as chatbot_tasks, turn_runner
from chatbot.consumers import ChatConsumer
from chatbot.history import decrypt_stored
from chatbot.kazi_messages import KaziMessageError, get_kazi_member
from chatbot.models import Chatroom, Member, Reminder
from chatbot.stream_v2_testkit import StreamV2TestCase, _ForceUser, _response, _text, _tool
from notifications.models import Notification
from orchestration import agent_loop, turns as turns_mod
from orchestration.coordinator import STOP_LEFT_REPLY_LINE
from orchestration.models import ActionReceipt, ShellHostGrant, Turn
from orchestration.shell import autopilot, host_grants
from workflows.models import Persona, WorkflowApprovalRecord

EMAIL = {"to": "example@example.com", "subject": "Hi", "text": "Hello"}
Seat = Chatroom.participants.through
needs_row_locks = skipUnless(connection.vendor == "postgresql", "needs Postgres row locks")


class PeopleOutCase(StreamV2TestCase):
    def setUp(self):
        super().setUp()
        self.team = Chatroom.objects.create()
        for member in (self.other_member, self.member, get_kazi_member()):
            self.team.participants.add(member)

    def _go(self, member=None):
        self.team.participants.remove(member or self.member)

    def _states(self, user=None):
        turns = Turn.objects.filter(room=self.team, user=user or self.user)
        return sorted(turns.values_list("state", "end_reason"), key=str)

    def _start(self, act):
        """Do ``act`` in another thread, on its own connection."""
        done = {}

        def run():
            try:
                done["result"] = act()
            except Exception as exc:
                done["error"] = exc
            finally:
                connection.close()

        thread = threading.Thread(target=run)
        thread.start()

        def finish():
            thread.join(15)
            self.assertNotIn("error", done)
            return done["result"]

        self.addCleanup(thread.join, 15)
        return finish, done

    def _blocks_or_ends(self, done):
        """True when it waits for this connection, False when it got through.

        pg_locks is live; pg_stat_activity is frozen for the whole transaction.
        """
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not done:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT count(*) FROM pg_locks "
                    "WHERE NOT granted AND pg_backend_pid() = ANY(pg_blocking_pids(pid))"
                )
                if cursor.fetchone()[0]:
                    return True
            time.sleep(0.02)
        return False

    def _wait_until_blocked(self, done):
        if not self._blocks_or_ends(done):
            self.fail(f"it never waited: {done}")

    def _removal_during(self, module, step, act, remove=None):
        """Start a removal right after ``step`` of ``act``; it has to wait for ``act``."""
        real, removals = getattr(module, step), []

        def then_remove(*args, **kwargs):
            result = real(*args, **kwargs)
            finish, done = self._start(remove or self._go)
            removals.append(finish)
            self._wait_until_blocked(done)
            return result

        with patch.object(module, step, then_remove):
            result = act()
        [finish] = removals
        finish()
        self.assertFalse(Seat.objects.filter(member__User=self.user, chatroom=self.team).exists())
        return result

    def _during_a_removal(self, act):
        """Start ``act`` while a removal is not saved yet; it has to wait for the removal."""
        with transaction.atomic():
            self._go()
            finish, done = self._start(act)
            self._wait_until_blocked(done)
        return finish()

    async def _ask_for_approval(self, comm):
        self.llm.queue(_response([_tool("c1", "send_email", dict(EMAIL))], stop_reason="tool_use"))
        await self._send(comm, "@kazi send it")
        paused = Turn.objects.filter(room=self.team, state="paused")
        self.assertTrue(await self._wait_for(paused.exists))
        await self.runner.drain(timeout=15)
        return await sync_to_async(paused.get)()


class WorkEndsTests(PeopleOutCase):
    def test_a_message_waiting_in_line_is_cancelled_and_the_room_sees_it(self):
        async def scenario():
            comm, _ = await self._connect(self.other, hello=True, room=self.team)
            turn = await sync_to_async(self._create_turn)("queued", room=self.team)
            await sync_to_async(self._go)()
            return turn, await self._drain(comm, done=lambda frames: self._turn_frames(frames))

        turn, frames = self._run(scenario())
        self.assertEqual(self._states(), [("cancelled", "user_cancel")])
        self.assertEqual(
            [(f["type"], f["turn_id"]) for f in self._turn_frames(frames)],
            [("turn.cancelled", str(turn.pk))],
        )

    def test_an_approval_that_waited_is_dead_also_after_coming_back(self):
        async def scenario():
            comm, _ = await self._connect(hello=True, room=self.team)
            watcher, _ = await self._connect(self.other, hello=True, room=self.team)
            paused = await self._ask_for_approval(comm)
            await self._drain(watcher)
            await sync_to_async(self._go)()
            frames = await self._drain(watcher, done=lambda seen: len(self._turn_frames(seen)) > 1)
            self.assertEqual(await sync_to_async(self._states)(), [("cancelled", "user_cancel")])
            await sync_to_async(self.team.participants.add)(self.member)
            back, _ = await self._connect(hello=True, room=self.team)
            self.llm.queue(_response([_text("There is nothing waiting.")]))
            await self._send(back, "yes")
            answered = Turn.objects.filter(room=self.team, state="completed")
            await self._send(back, "@kazi yes")
            self.assertTrue(await self._wait_for(answered.exists))
            await self.runner.drain(timeout=15)
            return paused, frames

        paused, frames = self._run(scenario())
        ended = self._turn_frames(frames, turn_id=paused.pk)
        self.assertEqual([f["type"] for f in ended], ["approval.resolved", "turn.cancelled"])
        self.assertEqual((ended[0]["decision"], ended[0]["by"]), ("cancelled", None))
        record = WorkflowApprovalRecord.objects.get(turn=paused)
        self.assertEqual((record.status, record.reviewed_by), ("cancelled", None))
        self.execute_tool.assert_not_called()

    def test_a_held_call_is_recorded_as_not_run(self):
        async def scenario():
            comm, _ = await self._connect(hello=True, room=self.team)
            paused = await self._ask_for_approval(comm)
            await sync_to_async(self._go)()
            return paused

        paused = self._run(scenario())
        call = paused.tool_calls.get()
        self.assertEqual((call.name, call.status), ("send_email", "skipped"))

    def test_a_held_call_is_recorded_also_when_nothing_after_the_change_runs(self):
        async def scenario():
            comm, _ = await self._connect(hello=True, room=self.team)
            paused = await self._ask_for_approval(comm)
            with patch("chatbot.room_people._after_leaving"):
                await sync_to_async(self._go)()
            return paused

        paused = self._run(scenario())
        self.assertEqual(self._states(), [("cancelled", "user_cancel")])
        self.assertEqual([(c.name, c.status) for c in paused.tool_calls.all()], [("send_email", "skipped")])

    def test_a_held_call_that_cannot_be_recorded_keeps_nobody_in_the_room(self):
        async def scenario():
            comm, _ = await self._connect(hello=True, room=self.team)
            await self._ask_for_approval(comm)
            with patch("chatbot.room_people.record_held_calls_not_run", side_effect=DatabaseError("no")):
                await sync_to_async(self._go)()

        self._run(scenario())
        self.assertFalse(self.team.participants.filter(pk=self.member.pk).exists())
        self.assertEqual(self._states(), [("cancelled", "user_cancel")])

    def test_a_running_answer_stops_before_its_next_step(self):
        async def scenario():
            comm, _ = await self._connect(hello=True, room=self.team)

            async def leave_while_thinking(_count):
                await sync_to_async(self._go)()

            self.llm.before_call = leave_while_thinking
            self.llm.queue(_response([_tool("c1", "web_search", {"query": "x"})], stop_reason="tool_use"))
            await self._send(comm, "@kazi look it up")
            ended = Turn.objects.filter(room=self.team, ended_at__isnull=False)
            self.assertTrue(await self._wait_for(ended.exists))
            await self.runner.drain(timeout=15)

        self._run(scenario())
        self.assertEqual(self._states(), [("cancelled", "user_cancel")])
        self.execute_tool.assert_not_called()
        self.assertEqual(len(self.llm.calls), 1)
        [saved] = self.team.chats.filter(member=get_kazi_member())
        reply, _payload = decrypt_stored(self.team, saved)
        self.assertIn(STOP_LEFT_REPLY_LINE.strip(), reply)
        self.assertNotIn("you stopped", reply)

    def test_a_yes_at_the_same_moment_does_not_run_the_action(self):
        async def scenario():
            comm, _ = await self._connect(hello=True, room=self.team)
            await self._ask_for_approval(comm)
            self.addCleanup(setattr, turns_mod, "_CONTINUE_RACE_HOOK", None)
            turns_mod._CONTINUE_RACE_HOOK = self._go
            await self._send(comm, "@kazi yes")
            open_turns = Turn.objects.filter(room=self.team, ended_at__isnull=True)
            self.assertTrue(await self._wait_for(lambda: not open_turns.exists()))
            await self.runner.drain(timeout=15)

        self._run(scenario())
        self.assertFalse(Seat.objects.filter(member=self.member, chatroom=self.team).exists())
        self.execute_tool.assert_not_called()
        self.assertEqual({s for s, _ in self._states()}, {"cancelled"})
        self.assertEqual(WorkflowApprovalRecord.objects.get(room_id=self.team.id).status, "cancelled")

    def _yes_with_removal_after(self, module, step):
        """Say yes, and take the person out right after ``step`` has been saved."""
        async def scenario():
            comm, _ = await self._connect(hello=True, room=self.team)
            await self._ask_for_approval(comm)
            real = getattr(module, step)

            def then_gone(*args, **kwargs):
                done = real(*args, **kwargs)
                self._go()
                return done

            with patch.object(module, step, then_gone):
                await self._send(comm, "@kazi yes")
                open_turns = Turn.objects.filter(room=self.team, ended_at__isnull=True)
                self.assertTrue(await self._wait_for(lambda: not open_turns.exists()))
                await self.runner.drain(timeout=15)

        self._run(scenario())
        self.assertFalse(Seat.objects.filter(member=self.member, chatroom=self.team).exists())
        return WorkflowApprovalRecord.objects.get(room_id=self.team.id)

    def test_a_yes_that_only_restarted_the_turn_does_not_run_the_action(self):
        record = self._yes_with_removal_after(turn_runner, "continue_pause_turn")
        self.assertEqual(record.status, "cancelled")
        self.execute_tool.assert_not_called()
        self.assertEqual(len(self.llm.calls), 1)

    def test_a_yes_that_was_used_stops_at_the_next_step(self):
        record = self._yes_with_removal_after(agent_loop, "_consume_pending_approval_sync")
        self.assertEqual(record.status, "approved")
        self.assertIn(("cancelled", "user_cancel"), self._states())
        self.assertEqual(len(self.llm.calls), 1)
        self.execute_tool.assert_not_called()

    @needs_row_locks
    def test_a_removal_waits_for_a_yes_that_is_being_saved(self):
        placeholder = self._create_turn("running", room=self.team)
        paused = self._create_turn("paused", room=self.team, pause_kind="approval")
        with transaction.atomic():
            self.assertIsNotNone(turns_mod.continue_pause(placeholder, paused))
            finish, done = self._start(self._go)
            self._wait_until_blocked(done)
            self.assertEqual(done, {})
        finish()
        paused.refresh_from_db()
        self.assertEqual(paused.state, "running")
        self.assertIsNotNone(paused.cancel_requested_at)

    def test_the_work_of_the_others_goes_on(self):
        for state in ("queued", "paused", "running"):
            self._create_turn(state, user=self.other, room=self.team)
            self._create_turn(state, room=self.team)
        self._create_turn("queued")
        self._go()
        self.assertEqual({s for s, _ in self._states()}, {"cancelled", "running"})
        self.assertIsNotNone(Turn.objects.get(user=self.user, state="running").cancel_requested_at)
        self.assertEqual(self._states(self.other), [("paused", None), ("queued", None), ("running", None)])
        self.assertIsNone(Turn.objects.get(user=self.other, state="running").cancel_requested_at)
        self.assertTrue(Turn.objects.filter(room=self.room, state="queued").exists())

    def test_nobody_goes_when_their_work_cannot_be_stopped(self):
        self._create_turn("queued", room=self.team)
        with patch("chatbot.room_people._stop_turns", side_effect=DatabaseError("no")):
            with self.assertRaises(DatabaseError):
                self._go()
        self.assertTrue(self.team.participants.filter(pk=self.member.pk).exists())
        self.assertEqual(self._states(), [("queued", None)])

    def test_a_failure_after_the_change_undoes_nothing_and_the_rest_goes_on(self):
        self._create_turn("queued", room=self.team)
        host_grants.grant(self.user.id, self.team.id, "mine.example.com")
        with ExitStack() as stack:
            for name in ("clear_loop_state", "broadcast_terminal", "end_old_window"):
                stack.enter_context(patch(f"chatbot.room_people.{name}", side_effect=ConnectionError("down")))
            self._go()
        self.assertFalse(self.team.participants.filter(pk=self.member.pk).exists())
        self.assertEqual(self._states(), [("cancelled", "user_cancel")])
        # The receipt is the last step of all.
        self.assertTrue(ActionReceipt.objects.filter(action=host_grants.REVOKE_ACTION).exists())

    def test_deleting_the_member_ends_their_work_in_every_room(self):
        self._create_turn("queued", room=self.team)
        self._create_turn("queued")
        self._create_turn("queued", user=self.other, room=self.team)
        host_grants.grant(self.user.id, self.team.id, "mine.example.com")
        self.member.delete()
        self.assertEqual(
            set(Turn.objects.filter(user=self.user).values_list("state", "end_reason")),
            {("cancelled", "user_cancel")},
        )
        self.assertEqual(self._states(self.other), [("queued", None)])
        self.assertEqual(host_grants.active_hosts(self.team.id), [])

    def test_deleting_both_members_of_one_person_at_once_ends_their_work(self):
        self.team.participants.add(Member.objects.create(User=self.user))
        self._create_turn("queued", room=self.team)
        host_grants.grant(self.user.id, self.team.id, "mine.example.com")
        Member.objects.filter(User=self.user).delete()
        self.assertEqual(self._states(), [("cancelled", "user_cancel")])
        self.assertEqual(host_grants.active_hosts(self.team.id), [])

    def test_someone_with_a_second_seat_is_not_out(self):
        self.team.participants.add(Member.objects.create(User=self.user))
        self._create_turn("queued", room=self.team)
        self._go()
        self.assertEqual(self._states(), [("queued", None)])

    def _both_seats_go_at_the_same_moment(self, take_out):
        second = Member.objects.create(User=self.user)
        self.team.participants.add(second)
        self._create_turn("queued", room=self.team)
        host_grants.grant(self.user.id, self.team.id, "mine.example.com")
        persona = Persona.objects.create(user=self.user, name="Scout", room=self.team, status="active")
        with transaction.atomic():
            take_out(self.member)
            finish, done = self._start(lambda: take_out(second))
            self._blocks_or_ends(done)
        finish()
        self.assertFalse(Seat.objects.filter(member__User=self.user, chatroom=self.team).exists())
        persona.refresh_from_db()
        self.assertEqual(
            (self._states(), host_grants.active_hosts(self.team.id), persona.room),
            ([("cancelled", "user_cancel")], [], None),
        )

    @needs_row_locks
    def test_two_seats_removed_at_the_same_moment_end_their_work(self):
        self._both_seats_go_at_the_same_moment(self._go)

    @needs_row_locks
    def test_two_members_deleted_at_the_same_moment_end_their_work(self):
        self._both_seats_go_at_the_same_moment(lambda member: member.delete())

    def test_a_pause_that_came_too_late_does_not_wait_for_their_return(self):
        self._go()
        self._create_turn("paused", room=self.team, pause_kind="approval")
        self.team.participants.add(self.member)
        self.assertEqual(self._states(), [("cancelled", "user_cancel")])


class NothingStartsTests(PeopleOutCase):
    def _run_one_queued(self, before):
        async def scenario():
            comm, _ = await self._connect(hello=True, room=self.team)
            with patch.object(self.runner, "submit"):
                await self._send(comm, "@kazi hi")
                queued = Turn.objects.filter(room=self.team, state="queued")
                self.assertTrue(await self._wait_for(queued.exists))
            await sync_to_async(before)()
            await self.runner.submit(self.team.id, self.user.id)
            await self.runner.drain(timeout=15)

        self._run(scenario())

    def test_a_turn_for_someone_who_is_out_never_starts(self):
        """The last net: the row is taken out below everything that ends their work."""
        self._run_one_queued(Seat.objects.filter(member=self.member, chatroom=self.team).delete)
        self.assertEqual(self._states(), [("failed", "not_in_room")])
        self.assertEqual(self.llm.calls, [])

    def test_a_turn_for_an_account_that_is_off_never_starts(self):
        def switch_off():
            type(self.user).objects.filter(pk=self.user.pk).update(is_active=False)

        self._run_one_queued(switch_off)
        self.assertEqual(self._states(), [("failed", "not_in_room")])
        self.assertEqual(self.llm.calls, [])

    def test_a_turn_for_someone_in_the_room_starts(self):
        self._run_one_queued(lambda: None)
        self.assertEqual([s for s, _ in self._states()], ["completed"])


class ThingsSwitchedOnTests(PeopleOutCase):
    def test_websites_they_allowed_end_and_those_of_others_stay(self):
        self.assertEqual(host_grants.grant(self.user.id, self.team.id, "mine.example.com"), "mine.example.com")
        self.assertEqual(host_grants.grant(self.other.id, self.team.id, "theirs.example.com"), "theirs.example.com")
        self._go()
        self.assertEqual(host_grants.active_hosts(self.team.id), ["theirs.example.com"])
        self.assertIsNotNone(ShellHostGrant.objects.get(host="mine.example.com").revoked_at)
        self.assertEqual(ActionReceipt.objects.filter(action=host_grants.REVOKE_ACTION).count(), 1)

    def _allow(self):
        return host_grants.grant(self.user.id, self.team.id, "mine.example.com")

    def test_a_website_is_not_allowed_by_someone_who_went_after_the_first_look(self):
        real = host_grants.denial_reason

        def then_gone(*args):
            reason = real(*args)
            self._go()
            return reason

        with patch.object(host_grants, "denial_reason", then_gone):
            self.assertIsNone(self._allow())
        self.assertEqual(host_grants.active_hosts(self.team.id), [])

    @needs_row_locks
    def test_a_removal_waits_for_a_website_that_is_being_allowed_and_ends_it(self):
        self.assertEqual(self._removal_during(host_grants, "_receipt", self._allow), "mine.example.com")
        self.assertEqual(host_grants.active_hosts(self.team.id), [])

    @needs_row_locks
    def test_deleting_the_member_waits_for_a_website_that_is_being_allowed_and_ends_it(self):
        allowed = self._removal_during(host_grants, "_receipt", self._allow, remove=self.member.delete)
        self.assertEqual(allowed, "mine.example.com")
        self.assertEqual(host_grants.active_hosts(self.team.id), [])

    @needs_row_locks
    def test_a_website_waits_for_a_removal_and_is_refused(self):
        self.assertIsNone(self._during_a_removal(self._allow))
        self.assertEqual(host_grants.active_hosts(self.team.id), [])

    def test_their_assistant_goes_back_to_them(self):
        persona = Persona.objects.create(user=self.user, name="Scout", room=self.team, status="active")
        self._go(self.other_member)
        persona.refresh_from_db()
        self.assertEqual(persona.room, self.team)
        self._go()
        persona.refresh_from_db()
        self.assertIsNone(persona.room)

    def test_autopilot_ends(self):
        with patch.object(autopilot, "can_arm", return_value=True):
            self.assertTrue(autopilot.arm(self.user.id, self.team.id))
            self.assertTrue(autopilot.arm(self.user.id, self.room.id))
        self._go()
        self.assertFalse(autopilot.is_armed(self.user.id, self.team.id))
        self.assertTrue(autopilot.is_armed(self.user.id, self.room.id))
        self.assertIsNone(autopilot.status(self.user.id, self.team.id))
        self.assertEqual(ActionReceipt.objects.filter(action=autopilot.DISARM_ACTION).count(), 1)

    def test_autopilot_that_could_not_be_ended_does_not_wait_for_their_return(self):
        with patch.object(autopilot, "can_arm", return_value=True):
            autopilot.arm(self.user.id, self.team.id)
        with patch("chatbot.room_people._after_leaving"):
            self._go()
            self.assertFalse(autopilot.is_armed(self.user.id, self.team.id))
            self.team.participants.add(self.member)
        self.assertIsNotNone(autopilot.status(self.user.id, self.team.id))
        self.assertFalse(autopilot.is_armed(self.user.id, self.team.id))

    def test_autopilot_switched_on_after_coming_back_outlives_a_late_ending(self):
        late = []
        with patch("chatbot.room_people._once_saved", lambda step, *args: late.append((step, args))):
            self._go()
            self.team.participants.add(self.member)
        with patch.object(autopilot, "can_arm", return_value=True):
            self.assertTrue(autopilot.arm(self.user.id, self.team.id))
        self.assertEqual(len(late), 2)
        for step, args in late:
            step(*args)
        self.assertTrue(autopilot.is_armed(self.user.id, self.team.id))


class LaterTests(PeopleOutCase):
    def _reminder(self, **extra):
        return Reminder.objects.create(
            user=self.user, room=self.team, content="call the bank",
            scheduled_time=timezone.now() + timedelta(hours=1), **extra,
        )

    def test_a_reminder_of_someone_who_is_out_reaches_them_and_not_the_room(self):
        reminder = self._reminder()
        self._go()
        self.assertEqual(chatbot_tasks._deliver_reminder(reminder), (True, "in_app"))
        self.assertEqual(self.team.chats.count(), 0)
        note = Notification.objects.get(user=self.user, event_type="reminder.due")
        self.assertEqual((note.body, note.related_room), ("call the bank", None))

    def test_a_reminder_is_private_when_the_people_cannot_be_read(self):
        reminder = self._reminder()
        with patch("chatbot.room_access.Chatroom.participants.through.objects.filter", side_effect=DatabaseError("no")):
            self.assertEqual(chatbot_tasks._deliver_reminder(reminder), (True, "in_app"))
        self.assertEqual(self.team.chats.count(), 0)

    def test_a_retry_after_they_went_still_reaches_them(self):
        reminder = self._reminder(priority="high", via_email=True)
        self._go()
        self.assertEqual(chatbot_tasks._deliver_reminder(reminder, create_notification=False), (True, "in_app"))
        self.assertEqual(self.team.chats.count(), 0)

    def _due(self, **extra):
        """A reminder whose time has come. ``save`` refuses a time in the past."""
        reminder = self._reminder(**extra)
        Reminder.objects.filter(pk=reminder.pk).update(scheduled_time=timezone.now() - timedelta(seconds=5))
        reminder.refresh_from_db()
        return reminder

    def test_a_retry_after_they_went_does_not_notify_them_twice(self):
        reminder = self._due(priority="high", via_email=True)
        with patch.object(chatbot_tasks, "persist_kazi_message", side_effect=KaziMessageError("no key")):
            self.assertEqual(chatbot_tasks._deliver_reminder(reminder), (False, "chat"))
        first = Notification.objects.get(event_type="reminder.due")
        self.assertEqual(first.related_room, self.team)
        self._go()
        self.assertEqual(chatbot_tasks._deliver_reminder(reminder, create_notification=False), (True, "in_app"))
        note = Notification.objects.get(event_type="reminder.due")
        self.assertEqual((note.pk, note.related_room), (first.pk, None))

    def test_a_notification_from_before_its_time_is_not_this_delivery(self):
        reminder = self._due(priority="high", via_email=True)
        old = Notification.objects.create(
            user=self.user, event_type="reminder.due", title="Reminder", related_reminder=reminder,
        )
        Notification.objects.filter(pk=old.pk).update(created_at=timezone.now() - timedelta(days=1))
        self._go()
        self.assertEqual(chatbot_tasks._deliver_reminder(reminder, create_notification=False), (True, "in_app"))
        self.assertEqual(Notification.objects.filter(event_type="reminder.due").count(), 2)

    @override_settings(IN_PROCESS_SCHEDULER=True)
    def test_the_log_names_where_it_went_also_when_they_came_back_since(self):
        reminder = self._due(via_email=True)
        self._go()

        def back_and_failed(*_args):
            self.team.participants.add(self.member)
            return False

        with patch("chatbot.reminder_channels.channel_ready", return_value=(True, "")), \
             patch.object(chatbot_tasks, "_send_extra_channel", back_and_failed):
            chatbot_tasks.send_reminder.apply(args=(reminder.pk,))
        reminder.refresh_from_db()
        self.assertEqual(reminder.status, "sent")
        self.assertEqual(self.team.chats.count(), 0)
        self.assertTrue(reminder.error_log.endswith("delivered in-app"), reminder.error_log)

    def test_the_log_names_what_failed_also_when_they_went_since(self):
        reminder = self._due(priority="high", via_email=True)

        def gone_before_the_retry(_retries):
            self._go()
            Reminder.objects.filter(pk=reminder.pk).update(scheduled_time=timezone.now() - timedelta(days=30))
            return 0

        with patch.object(chatbot_tasks, "persist_kazi_message", side_effect=KaziMessageError("no key")), \
             patch.object(chatbot_tasks, "_reminder_retry_delay", gone_before_the_retry):
            chatbot_tasks.send_reminder.apply(args=(reminder.pk,))
        reminder.refresh_from_db()
        self.assertEqual(
            (reminder.status, reminder.error_log), ("failed", "dead letter after 2 delivery attempt(s) on chat"),
        )

    @needs_row_locks
    def test_a_removal_waits_for_a_reminder_that_is_being_posted(self):
        reminder = self._reminder()
        done = self._removal_during(
            chatbot_tasks, "persist_kazi_message", lambda: chatbot_tasks._deliver_reminder(reminder),
        )
        self.assertEqual(done, (True, "chat"))
        self.assertEqual(self.team.chats.count(), 1)

    @needs_row_locks
    def test_a_reminder_waits_for_a_removal_and_stays_private(self):
        reminder = self._reminder()
        self.assertEqual(
            self._during_a_removal(lambda: chatbot_tasks._deliver_reminder(reminder)), (True, "in_app"),
        )
        self.assertEqual(self.team.chats.count(), 0)

    def test_a_reminder_of_someone_here_is_posted_in_the_room(self):
        self.assertEqual(chatbot_tasks._deliver_reminder(self._reminder()), (True, "chat"))
        self.assertEqual(self.team.chats.count(), 1)

    def test_a_failed_reminder_does_not_point_them_to_the_room(self):
        reminder = self._reminder()
        self._go()
        chatbot_tasks._finalize_failed_delivery(reminder, 1, "in_app")
        self.assertIsNone(Notification.objects.get(event_type="system.warning").related_room)

    def _nudge(self):
        with patch.object(chatbot_tasks, "_proactive_allowed", return_value=True), \
             patch.object(chatbot_tasks, "_build_nudge_message", return_value=("Still there?", "idle")):
            chatbot_tasks.send_idle_nudge(self.team.id, self.user.id, timezone.now().isoformat())
        return self.team.chats.count()

    def test_no_nudge_for_someone_who_is_out(self):
        self._go()
        self.assertEqual(self._nudge(), 0)

    @needs_row_locks
    def test_a_nudge_waits_for_a_removal_and_is_not_written(self):
        self.assertEqual(self._during_a_removal(self._nudge), 0)

    def test_a_nudge_for_someone_here(self):
        self.assertEqual(self._nudge(), 1)


@override_settings(PRESENCE_BEAT_SECONDS=3600)
class LineWasDownTests(PeopleOutCase):
    def _knock(self, protocols, talk=False):
        async def scenario():
            app = _ForceUser(URLRouter(chatbot.routing.websocket_urlpatterns), self.user)
            comm = WebsocketCommunicator(app, f"/ws/chat/{self.team.id}/", subprotocols=protocols)
            accepted, chosen = await comm.connect(timeout=5)
            sent = []
            if not accepted:
                return accepted, None, sent, chosen
            if talk:
                await comm.send_json_to({
                    "command": "new_message", "from": self.user.username,
                    "message": "@kazi hi", "chatid": str(self.team.id),
                })
            while True:
                output = await asyncio.wait_for(comm.receive_output(timeout=5), 5)
                if output["type"] == "websocket.close":
                    break
                sent.append(output)
            await comm.receive_nothing(timeout=0.2)
            await comm.disconnect()
            return accepted, chosen, sent, output.get("code")

        return self._run(scenario())

    def test_a_page_that_comes_back_gets_the_final_answer(self):
        self._go()
        for protocols, chosen in ((["kazi.v2", "kazi.v1"], "kazi.v2"), (["kazi.v1"], "kazi.v1"), (None, None)):
            with self.subTest(protocols=protocols):
                self.assertEqual(self._knock(protocols), (True, chosen, [], 4003))

    def test_it_is_told_nothing_else_and_can_say_nothing(self):
        self._go()
        with patch("chatbot.presence.connect") as online, patch.object(ChatConsumer, "receive") as heard:
            self.assertEqual(self._knock(["kazi.v2"], talk=True), (True, "kazi.v2", [], 4003))
        online.assert_not_called()
        heard.assert_not_called()
        self.assertEqual(self.team.chats.count(), 0)
        self.assertEqual(self._states(), [])
