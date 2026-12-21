"""#450: the database itself refuses edits of saved action receipts."""
from importlib import import_module
from types import SimpleNamespace

from django.contrib.auth import get_user_model
from django.db import DatabaseError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import SimpleTestCase, TestCase, TransactionTestCase

from chatbot.models import Chatroom
from orchestration.models import ActionReceipt

migration = import_module("orchestration.migrations.0008_receipts_refuse_updates")

BEFORE = [("orchestration", "0007_turn_stream_seq")]
WITH_TRIGGER = [("orchestration", "0008_receipts_refuse_updates")]
CHANGED = {
    "action": "other", "service": "other", "params": {"a": 2}, "result": {"a": 2},
    "status": "cancelled", "reversible": True, "undo_action": "x", "undo_params": {"a": 2},
    "reason": "other",
}


def receipt_triggers():
    with connection.cursor() as cursor:
        if connection.vendor == "sqlite":
            cursor.execute(
                "SELECT name FROM sqlite_master WHERE type = 'trigger' AND tbl_name = %s", [migration.TABLE]
            )
        else:
            cursor.execute(
                "SELECT tgname FROM pg_trigger WHERE tgrelid = %s::regclass AND NOT tgisinternal", [migration.TABLE]
            )
        return {row[0] for row in cursor.fetchall()}


def expected_triggers():
    if connection.vendor == "sqlite":
        return {"kazi_receipt_append_only", "kazi_receipt_room_only_cleared"}
    return {"kazi_receipt_append_only"}


class ReceiptTriggerTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("kim", "example@example.com", "pw")
        self.room = Chatroom.objects.create()
        self.receipt = ActionReceipt.objects.create(user=self.user, room=self.room, action="a", params={"a": 1})
        self.rows = ActionReceipt.objects.filter(pk=self.receipt.pk)

    def refused(self, edit):
        before = self.rows.values().get()
        with self.assertRaisesMessage(DatabaseError, migration.REFUSED), transaction.atomic():
            edit()
        self.assertEqual(self.rows.values().get(), before)

    def test_the_trigger_is_present_after_all_migrations(self):
        self.assertEqual(receipt_triggers(), expected_triggers())

    def test_update_is_refused_for_every_field(self):
        other = get_user_model().objects.create_user("lee", "lee@example.com", "pw")
        values = dict(CHANGED, user=other, created_at=self.user.date_joined, room=Chatroom.objects.create(), id=9999)
        self.assertEqual(set(values), {f.name for f in ActionReceipt._meta.concrete_fields})
        for name, value in values.items():
            with self.subTest(field=name):
                self.refused(lambda: self.rows.update(**{name: value}))

    def test_bulk_update_and_raw_sql_are_refused(self):
        self.receipt.status = "cancelled"
        self.refused(lambda: ActionReceipt.objects.bulk_update([self.receipt], ["status"]))

        def raw():
            with connection.cursor() as cursor:
                cursor.execute("UPDATE orchestration_actionreceipt SET status = 'cancelled'")
        self.refused(raw)

    def test_clearing_the_room_cannot_carry_another_edit(self):
        self.refused(lambda: self.rows.update(room=None, status="cancelled"))

    def test_deleting_a_room_keeps_its_receipts(self):
        self.room.delete()
        self.receipt.refresh_from_db()
        self.assertIsNone(self.receipt.room_id)
        self.assertEqual(self.receipt.status, "success")
        self.assertEqual(self.receipt.params, {"a": 1})

    def test_deleting_an_account_still_deletes_its_receipts(self):
        self.user.delete()
        self.assertFalse(self.rows.exists())


class SqliteColumnListTests(SimpleTestCase):
    def test_the_sqlite_trigger_names_every_column_but_the_room(self):
        columns = {f.column for f in ActionReceipt._meta.concrete_fields}
        self.assertEqual(set(migration.COLUMNS), columns - {"room_id"})
        self.assertEqual(len(migration.COLUMNS), len(set(migration.COLUMNS)))

    def test_another_database_stops_the_migration(self):
        editor = SimpleNamespace(connection=SimpleNamespace(vendor="mysql"), execute=self.fail)
        with self.assertRaisesMessage(NotImplementedError, "No receipt trigger for mysql"):
            migration._run(migration.POSTGRES, migration.SQLITE)(None, editor)


class ReceiptTriggerMigrationTests(TransactionTestCase):
    def migrate(self, targets):
        executor = MigrationExecutor(connection)
        executor.migrate(targets)

    def test_the_migration_can_be_undone_and_run_again(self):
        self.addCleanup(self.migrate, WITH_TRIGGER)
        user = get_user_model().objects.create_user("kim", "example@example.com", "pw")
        receipt = ActionReceipt.objects.create(user=user, action="a", params={"a": 1})
        rows = ActionReceipt.objects.filter(pk=receipt.pk)

        self.migrate(BEFORE)
        self.assertEqual(receipt_triggers(), set())
        self.assertEqual(rows.update(reason="before the trigger"), 1)

        self.migrate(WITH_TRIGGER)
        self.assertEqual(receipt_triggers(), expected_triggers())
        self.assertEqual(rows.values_list("reason", "params").get(), ("before the trigger", {"a": 1}))
        with self.assertRaisesMessage(DatabaseError, migration.REFUSED), transaction.atomic():
            rows.update(reason="after the trigger")
        self.assertEqual(rows.values_list("reason", flat=True).get(), "before the trigger")
