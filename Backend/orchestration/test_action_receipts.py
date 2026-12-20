import threading
import time
from datetime import timedelta
from unittest import skipUnless
from unittest.mock import AsyncMock, patch

from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from django.db import connection
from django.test import Client, TransactionTestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from chatbot.models import Chatroom, Member, Reminder
from orchestration import action_receipts, agent_loop
from orchestration.models import ActionReceipt
from orchestration.action_receipts import (
    fetch_recent_receipts,
    format_receipt_list,
    record_action_receipt,
    undo_last_action,
)
from orchestration.tool_router import ReminderConnector


def _receipt_count():
    return ActionReceipt.objects.count()


class AppendOnlyReceiptTests(TransactionTestCase):
    """MR-1: receipts are append-only — repeat actions must not overwrite the
    audit trail, and a cancelled receipt must never be resurrected."""

    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="receipt-user", email="example@example.com", password="fake-token",  # nosec B106 — test fixture — fake credential
        )
        self.room = Chatroom.objects.create()
        self.room_id = self.room.id

    async def _record(self, status="success"):
        return await record_action_receipt(
            user_id=self.user.id,
            room_id=self.room_id,
            action="set_reminder",
            service="reminder",
            params={"content": "call back"},
            result={"reminder_id": 42},
            status=status,
        )

    async def test_repeat_action_appends_rows(self):
        first = await self._record()
        second = await self._record()
        from asgiref.sync import sync_to_async
        self.assertNotEqual(first.id, second.id)
        count = await sync_to_async(_receipt_count)()
        self.assertEqual(count, 2)

    async def test_cancelled_receipt_is_not_resurrected_by_repeat(self):
        # A row as undo left it before #437, when it still edited receipts.
        from asgiref.sync import sync_to_async
        await sync_to_async(ActionReceipt.objects.create)(
            user=self.user, room=self.room, action="set_reminder", status="cancelled",
            reversible=True, undo_action="cancel_reminder", undo_params={"reminder_id": 42},
        )

        await self._record()

        def _rows():
            return list(ActionReceipt.objects.order_by("id").values_list("status", flat=True))

        statuses = await sync_to_async(_rows)()
        self.assertEqual(statuses, ["cancelled", "success"])

    async def test_undo_fetch_still_targets_latest_reversible_success(self):
        await self._record(status="error")
        latest = await self._record()

        receipts = await fetch_recent_receipts(
            user_id=self.user.id, room_id=self.room_id, limit=3, reversible_only=True,
        )
        self.assertEqual([r.id for r in receipts], [latest.id])


NOTHING_TO_UNDO = "I could not find a reversible action to undo."


class UndoAppendsOnlyTests(TransactionTestCase):
    """#437: undo adds a receipt and never edits one."""

    def setUp(self):
        self.user = self._user("undo-user")
        self.room = Chatroom.objects.create()
        member, _ = Member.objects.get_or_create(User=self.user)
        self.room.participants.add(member)

    def _user(self, name):
        return get_user_model().objects.create_user(
            username=name, email=f"{name}@example.com", password="fake-token",  # nosec B106 — test fixture — fake credential
        )

    def _reminder(self, content, user=None, room=None):
        return Reminder.objects.create(
            user=user or self.user, room=room or self.room, content=content,
            scheduled_time=timezone.now() + timedelta(days=1),
        )

    def _record(self, reminder):
        return async_to_sync(record_action_receipt)(
            user_id=reminder.user_id, room_id=reminder.room_id,
            action="set_reminder", service="reminder",
            params={"content": reminder.content, "time": "tomorrow"},
            result={"reminder_id": reminder.id}, status="success",
        )

    def _set(self, content, **kwargs):
        reminder = self._reminder(content, **kwargs)
        self._record(reminder)
        return reminder

    def _undo(self, room=None):
        return async_to_sync(undo_last_action)(
            user_id=self.user.id, room_id=(room or self.room).id,
        )

    def _status(self, reminder):
        return Reminder.objects.get(pk=reminder.pk).status

    def _cancel_receipts(self):
        return list(
            ActionReceipt.objects.filter(action="cancel_reminder")
            .order_by("id").values_list("params__reminder_id", flat=True)
        )

    def _recent(self):
        return async_to_sync(fetch_recent_receipts)(
            user_id=self.user.id, room_id=self.room.id, limit=5,
        )

    def _shown(self):
        """The chat's "Recent actions" lines without number and time."""
        lines = format_receipt_list(self._recent()).split("\n")[1:]
        return [line.split(" - ", 1)[1] for line in lines]

    def _panel(self):
        client = Client()
        client.force_login(self.user)
        response = client.get(reverse("chatbot:action-receipts", args=[self.room.id]))
        self.assertEqual(response.status_code, 200)
        return [
            (r["action"], r["status"], r["reversible"], r["summary"])
            for r in response.json()["receipts"]
        ]

    def test_undo_leaves_the_original_row_exactly_as_it_was(self):
        reminder = self._set("call back")
        before = ActionReceipt.objects.values().get()

        result = self._undo()

        self.assertEqual(result["status"], "success")
        self.assertEqual(self._status(reminder), "cancelled")
        self.assertEqual(ActionReceipt.objects.values().get(pk=before["id"]), before)
        self.assertEqual(self._cancel_receipts(), [reminder.id])

    def test_undo_sends_no_update_or_delete_to_the_receipts_table(self):
        self._set("call back")
        with CaptureQueriesContext(connection) as queries:
            self._undo()
        writes = [
            q["sql"].split()[0] for q in queries
            if ActionReceipt._meta.db_table in q["sql"]
            and q["sql"].split()[0] in ("INSERT", "UPDATE", "DELETE")
        ]
        self.assertEqual(writes, ["INSERT"])

    def test_each_undo_moves_to_the_reminder_before(self):
        first, second = self._set("first"), self._set("second")

        self._undo()
        self.assertEqual((self._status(first), self._status(second)), ("pending", "cancelled"))
        self._undo()
        self.assertEqual(self._status(first), "cancelled")
        self.assertEqual(self._undo(), {"status": "noop", "message": NOTHING_TO_UNDO})
        self.assertEqual(self._cancel_receipts(), [second.id, first.id])

    def test_one_undo_covers_a_reminder_that_was_set_twice(self):
        older, repeated = self._set("older"), self._set("repeated")
        self._record(repeated)

        self._undo()
        self._undo()

        self.assertEqual(self._cancel_receipts(), [repeated.id, older.id])
        self.assertEqual(self._status(older), "cancelled")

    def test_a_reminder_set_by_the_agent_can_be_undone(self):
        """Through the real connector and the agent loop's own receipt writer."""
        context = {"user_id": self.user.id, "room_id": self.room.id}
        params = {"content": "call back", "time": "tomorrow"}
        parsed = {"datetime": (timezone.now() + timedelta(days=1)).isoformat()}
        with patch("chatbot.tasks.schedule_reminder_delivery"), \
                patch("chatbot.reminder_service.LLMTimeParser.parse", AsyncMock(return_value=parsed)):
            result = async_to_sync(ReminderConnector().execute)(
                {**params, "action": "set_reminder"}, context,
            )
        self.assertEqual(result["status"], "success", result)
        async_to_sync(agent_loop._record_receipt)("set_reminder", params, result, context)

        reply = self._undo()

        self.assertEqual((reply["status"], Reminder.objects.get().status), ("success", "cancelled"), reply)

    def test_undo_works_when_the_reminder_is_due_soon_or_overdue(self):
        for seconds in (50, -20):
            with self.subTest(seconds=seconds):
                reminder = self._set(f"due in {seconds}")
                Reminder.objects.filter(pk=reminder.pk).update(
                    scheduled_time=timezone.now() + timedelta(seconds=seconds),
                )
                try:
                    status = self._undo()["status"]
                except Exception as exc:
                    status = type(exc).__name__
                self.assertEqual((status, self._status(reminder)), ("success", "cancelled"))

    def test_a_failed_receipt_write_undoes_nothing(self):
        reminder = self._set("call back")
        before = ActionReceipt.objects.values().get()
        with patch.object(ActionReceipt.objects, "create", side_effect=RuntimeError("store down")):
            with self.assertRaisesMessage(RuntimeError, "store down"):
                self._undo()
        self.assertEqual(self._status(reminder), "pending")
        self.assertEqual(ActionReceipt.objects.values().get(), before)

    def test_a_failed_undone_lookup_undoes_nothing(self):
        self._set("older")
        newest = self._set("newest")
        self._undo()
        with patch.object(
            action_receipts, "_undone_reminder_ids", side_effect=RuntimeError("store down"),
        ):
            with self.assertRaisesMessage(RuntimeError, "store down"):
                self._undo()
        self.assertEqual(self._cancel_receipts(), [newest.id])

    def test_a_sent_reminder_is_reported_and_nothing_older_is_cancelled(self):
        older, sent = self._set("older"), self._set("sent")
        Reminder.objects.filter(pk=sent.pk).update(status="sent")

        self.assertEqual(
            self._undo(), {"status": "noop", "message": "That reminder is already sent."},
        )
        self.assertEqual((self._status(older), self._status(sent)), ("pending", "sent"))
        self.assertEqual(self._cancel_receipts(), [])

    def test_two_undos_that_picked_the_same_receipt_add_one_receipt(self):
        reminder = self._set("call back")
        picked = ActionReceipt.objects.get()
        undo = async_to_sync(action_receipts._undo_reminder)

        self.assertEqual(undo(picked)["status"], "success")
        self.assertEqual(
            undo(ActionReceipt.objects.get(pk=picked.pk)),
            {"status": "noop", "message": "That reminder is already cancelled."},
        )
        self.assertEqual(self._cancel_receipts(), [reminder.id])

    @skipUnless(connection.vendor == "postgresql", "needs row locks")
    def test_two_overlapping_undos_add_one_receipt(self):
        """The first undo commits only once the second one waits for its row."""
        reminder = self._set("call back")
        both_picked = threading.Barrier(2, timeout=20)
        first_holds_the_row = threading.Event()
        real_undo, real_create = action_receipts._undo_reminder, action_receipts._create_receipt
        results = []

        async def undo_after_both_picked(receipt):
            both_picked.wait()
            return await real_undo(receipt)

        def create_once_the_other_waits(**kwargs):
            if not first_holds_the_row.is_set():
                first_holds_the_row.set()
                self._wait_until_this_connection_blocks_another()
            return real_create(**kwargs)

        def run():
            try:
                results.append(self._undo()["status"])
            except Exception as exc:
                results.append(repr(exc))
            finally:
                connection.close()

        with patch.object(action_receipts, "_undo_reminder", undo_after_both_picked), \
                patch.object(action_receipts, "_create_receipt", create_once_the_other_waits):
            threads = [threading.Thread(target=run) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=60)

        self.assertEqual(sorted(results), ["noop", "success"])
        self.assertEqual(self._cancel_receipts(), [reminder.id])

    @staticmethod
    def _wait_until_this_connection_blocks_another():
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT count(*) FROM pg_stat_activity"
                    " WHERE pg_backend_pid() = ANY(pg_blocking_pids(pid))"
                )
                if cursor.fetchone()[0]:
                    return
            time.sleep(0.02)
        raise TimeoutError("the second undo never waited for the first")

    def test_undo_stays_inside_the_user_and_the_room(self):
        other_room = Chatroom.objects.create()
        mine = self._set("mine")
        elsewhere = self._set("other room", room=other_room)
        theirs = self._set("other user", user=self._user("someone-else"))

        self._undo()

        self.assertEqual(
            [self._status(r) for r in (mine, elsewhere, theirs)],
            ["cancelled", "pending", "pending"],
        )
        self.assertEqual(self._undo()["message"], NOTHING_TO_UNDO)

    def test_another_users_cancel_receipt_does_not_mark_mine(self):
        mine = self._set("mine")
        ActionReceipt.objects.create(
            user=self._user("someone-else"), room=self.room, action="cancel_reminder",
            params={"reminder_id": mine.id}, status="success",
        )
        self.assertEqual(self._shown(), ["Reminder set: mine at tomorrow"])
        self._undo()
        self.assertEqual(self._status(mine), "cancelled")

    def test_a_row_edited_by_the_old_undo_still_reads_as_cancelled(self):
        older, edited = self._set("older"), self._reminder("edited")
        ActionReceipt.objects.create(
            user=self.user, room=self.room, action="set_reminder", status="cancelled",
            params={"content": "edited", "time": "tomorrow"}, reversible=True,
            undo_action="cancel_reminder", undo_params={"reminder_id": edited.id},
        )
        self.assertEqual(self._shown()[0], "Cancelled: Reminder set: edited at tomorrow")
        self.assertEqual(
            self._panel()[0],
            ("set_reminder", "cancelled", False, "Cancelled: Reminder set: edited at tomorrow"),
        )
        self._undo()
        self.assertEqual(self._cancel_receipts(), [older.id])

    def test_the_user_sees_which_actions_were_undone(self):
        self._set("kept")
        self._set("undone")
        self._undo()

        self.assertEqual(self._shown(), [
            "cancel reminder",
            "Cancelled: Reminder set: undone at tomorrow",
            "Reminder set: kept at tomorrow",
        ])
        self.assertEqual(self._panel(), [
            ("cancel_reminder", "success", False, "cancel reminder"),
            ("set_reminder", "cancelled", False, "Cancelled: Reminder set: undone at tomorrow"),
            ("set_reminder", "success", True, "Reminder set: kept at tomorrow"),
        ])

    def test_a_failed_action_is_never_shown_as_undone(self):
        reminder = self._set("call back")
        async_to_sync(record_action_receipt)(
            user_id=self.user.id, room_id=self.room.id, action="set_reminder",
            service="reminder", status="error", result={},
            params={"content": "broken", "time": "tomorrow", "reminder_id": reminder.id},
        )
        self._undo()
        self.assertIn("Failed: Reminder set: broken at tomorrow", self._shown())


class ReceiptLockTests(TransactionTestCase):
    """#437: a saved receipt cannot be edited, in code or in the admin."""

    def setUp(self):
        self.admin_user = get_user_model().objects.create_superuser(
            username="receipt-admin", email="example@example.com", password="fake-token",  # nosec B106 — test fixture — fake credential
        )
        self.receipt = ActionReceipt.objects.create(
            user=self.admin_user, action="send_email", status="success",
        )

    def _stored_status(self):
        return ActionReceipt.objects.get(pk=self.receipt.pk).status

    def test_saving_a_stored_receipt_is_refused(self):
        self.receipt.status = "cancelled"
        try:
            self.receipt.save(update_fields=["status"])
            refused = ""
        except ValueError as exc:
            refused = str(exc)
        self.assertEqual(refused, "ActionReceipt rows are append-only")
        self.assertEqual(self._stored_status(), "success")

    def test_the_admin_can_look_but_not_edit_or_add(self):
        client = Client()
        client.force_login(self.admin_user)
        change = reverse("admin:orchestration_actionreceipt_change", args=[self.receipt.pk])
        page = client.get(change)
        self.assertEqual(page.status_code, 200)
        self.assertNotContains(page, 'name="_save"')
        self.assertEqual(client.post(change, {"status": "cancelled"}).status_code, 403)
        add = reverse("admin:orchestration_actionreceipt_add")
        self.assertEqual(client.get(add).status_code, 403)
        self.assertEqual(self._stored_status(), "success")

    def test_the_admin_cannot_delete_a_receipt(self):
        client = Client()
        client.force_login(self.admin_user)
        delete = reverse("admin:orchestration_actionreceipt_delete", args=[self.receipt.pk])
        self.assertEqual(client.post(delete, {"post": "yes"}).status_code, 403)
        client.post(reverse("admin:orchestration_actionreceipt_changelist"), {
            "action": "delete_selected", "_selected_action": [self.receipt.pk], "post": "yes",
        })
        self.assertEqual(self._stored_status(), "success")

    def test_deleting_a_user_in_the_admin_takes_their_receipts_along(self):
        leaving = get_user_model().objects.create_user(
            username="leaving", password="fake-token",  # nosec B106 — test fixture — fake credential
        )
        ActionReceipt.objects.create(user=leaving, action="send_email", status="success")
        client = Client()
        client.force_login(self.admin_user)
        meta = get_user_model()._meta
        delete = reverse(f"admin:{meta.app_label}_{meta.model_name}_delete", args=[leaving.pk])
        self.assertEqual(client.post(delete, {"post": "yes"}).status_code, 302)
        self.assertFalse(get_user_model().objects.filter(pk=leaving.pk).exists())
        self.assertEqual(list(ActionReceipt.objects.all()), [self.receipt])
