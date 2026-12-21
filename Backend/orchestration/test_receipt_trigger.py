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
TRIGGERS = {"kazi_receipt_append_only"}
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


class ReceiptTriggerTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("kim", "example@example.com", "pw")
        self.room = Chatroom.objects.create()
        self.receipt = ActionReceipt.objects.create(user=self.user, room=self.room, action="a", params={"a": 1})
        self.rows = ActionReceipt.objects.filter(pk=self.receipt.pk)

    def refused(self, edit, rows=None):
        rows = self.rows if rows is None else rows
        before = rows.values().get()
        with self.assertRaisesMessage(DatabaseError, migration.REFUSED), transaction.atomic():
            edit()
        self.assertEqual(rows.values().get(), before)

    def every_field_is_refused(self, rows):
        other = get_user_model().objects.create_user("lee", "lee@example.com", "pw")
        values = dict(CHANGED, user=other, created_at=self.user.date_joined, room=Chatroom.objects.create(), id=9999)
        self.assertEqual(set(values), {f.name for f in ActionReceipt._meta.concrete_fields})
        for name, value in values.items():
            with self.subTest(field=name):
                self.refused(lambda: rows.update(**{name: value}), rows)

    def test_the_trigger_is_present_after_all_migrations(self):
        self.assertEqual(receipt_triggers(), TRIGGERS)

    def test_update_is_refused_for_every_field(self):
        self.every_field_is_refused(self.rows)

    def test_a_receipt_with_no_room_refuses_every_field_too(self):
        # A deleted room leaves room_id empty: the rest of the row must still hold.
        roomless = ActionReceipt.objects.create(user=self.user, action="a", params={"a": 1})
        self.every_field_is_refused(ActionReceipt.objects.filter(pk=roomless.pk))

    def test_bulk_update_and_raw_sql_are_refused(self):
        self.receipt.status = "cancelled"
        self.refused(lambda: ActionReceipt.objects.bulk_update([self.receipt], ["status"]))

        def raw():
            with connection.cursor() as cursor:
                cursor.execute("UPDATE orchestration_actionreceipt SET status = 'cancelled'")
        self.refused(raw)

    def test_sqlite_refuses_a_new_id_through_rowid(self):
        if connection.vendor != "sqlite":
            self.skipTest("rowid is SQLite's")

        for sql in (
            "UPDATE orchestration_actionreceipt SET rowid = 9999",
            "UPDATE orchestration_actionreceipt SET _rowid_ = 9999",
            "UPDATE orchestration_actionreceipt SET oid = 9999",
        ):
            with self.subTest(sql=sql):
                def raw():
                    with connection.cursor() as cursor:
                        cursor.execute(sql)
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


class SqliteColumnListTests(TestCase):
    def test_the_sqlite_trigger_names_every_column_but_the_room(self):
        # Reads the trigger in the database, so a later migration that rebuilds
        # the table must create it again with any new column.
        if connection.vendor != "sqlite":
            self.skipTest("PostgreSQL compares whole rows")
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'trigger' AND name = 'kazi_receipt_append_only'"
            )
            sql = cursor.fetchone()[0]
        self.assertIn("WHEN NEW.room_id IS NOT NULL OR", sql)
        for field in ActionReceipt._meta.concrete_fields:
            if field.column != "room_id":
                with self.subTest(column=field.column):
                    self.assertIn(f"NEW.{field.column} IS NOT OLD.{field.column}", sql)


class OtherDatabaseTests(SimpleTestCase):
    def test_another_database_stops_the_migration(self):
        editor = SimpleNamespace(connection=SimpleNamespace(vendor="mysql"), execute=self.fail)
        with self.assertRaisesMessage(NotImplementedError, "No receipt trigger for mysql"):
            migration._run(migration.POSTGRES, migration.SQLITE)(None, editor)


class ReceiptTriggerMigrationTests(TransactionTestCase):
    def migrate(self, targets):
        executor = MigrationExecutor(connection)
        executor.migrate(targets)

    def migrate_to_the_latest(self):
        self.migrate(MigrationExecutor(connection).loader.graph.leaf_nodes())

    def test_the_migration_can_be_undone_and_run_again(self):
        self.addCleanup(self.migrate_to_the_latest)
        user = get_user_model().objects.create_user("kim", "example@example.com", "pw")
        receipt = ActionReceipt.objects.create(user=user, action="a", params={"a": 1})
        rows = ActionReceipt.objects.filter(pk=receipt.pk)

        self.migrate(BEFORE)
        self.assertEqual(receipt_triggers(), set())
        self.assertEqual(rows.update(reason="before the trigger"), 1)

        self.migrate(WITH_TRIGGER)
        self.assertEqual(receipt_triggers(), TRIGGERS)
        self.assertEqual(rows.values_list("reason", "params").get(), ("before the trigger", {"a": 1}))
        with self.assertRaisesMessage(DatabaseError, migration.REFUSED), transaction.atomic():
            rows.update(reason="after the trigger")
        self.assertEqual(rows.values_list("reason", flat=True).get(), "before the trigger")
