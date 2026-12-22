"""#380: the migrations describe the models, and an older database gets there with its data."""
from io import StringIO
from pathlib import Path

from django.apps import apps
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.db import DatabaseError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, TransactionTestCase

from orchestration.models import ActionReceipt

BEFORE = [
    ("notifications", "0001_initial"),
    ("orchestration", "0008_receipts_refuse_updates"),
    ("travel", "0003_bookingreference_fields"),
    ("users", "0018_rename_mathia_to_kazi"),
    ("workflows", "0016_workflowapprovalrecord_turn"),
]
OURS = ["Api", "chatbot", "notifications", "orchestration", "payments", "travel", "users", "workflows"]
OLD_NAMES = {
    "orchestration_actionreceipt_user_room_created_idx",
    "users_corre_user_id_created_idx", "users_corre_user_id_intent_idx", "users_corre_correction_type_idx",
    "workflows__status_8e49c0_idx", "workflows_s_workflo_7f6e2a_idx", "workflows_s_status_9c3f21_idx",
    "workflows__status_a91d5e_idx", "workflows__workflo_0aa786_idx", "workflows__user_id_6abce3_idx",
    "workflows__workflo_605af4_idx", "workflows_w_workflo_6d74e6_idx",
}


class DriftTests(TestCase):
    def test_every_app_of_ours_is_checked(self):
        backend = Path(settings.BASE_DIR)
        ours = [app.label for app in apps.get_app_configs()
                if Path(app.path).parent == backend and (Path(app.path) / "migrations").is_dir()]
        self.assertEqual(sorted(ours, key=str.lower), OURS)

    def test_every_model_change_has_its_migration(self):
        out = StringIO()
        try:
            # Not interactive: a renamed field would otherwise wait for an answer.
            call_command("makemigrations", *OURS, check_changes=True, dry_run=True, interactive=False, stdout=out)
        except SystemExit:
            self.fail(f"Run makemigrations and commit the result:\n{out.getvalue()}")


class UpgradeTests(TransactionTestCase):
    """Goes back to BEFORE and forward again, so later migrations of these apps must be reversible."""

    def _migrate(self, targets):
        MigrationExecutor(connection).migrate(targets)

    def _latest(self):
        self._migrate(MigrationExecutor(connection).loader.graph.leaf_nodes())

    def _indexes(self):
        found = {}
        with connection.cursor() as cursor:
            for app, _ in BEFORE:
                for model in apps.get_app_config(app).get_models():
                    constraints = connection.introspection.get_constraints(cursor, model._meta.db_table)
                    found.update({name: tuple(c["columns"]) for name, c in constraints.items() if c["index"]})
        return found

    def test_an_older_database_gets_the_indexes_and_keeps_its_receipts(self):
        self.addCleanup(self._latest)
        wanted = {
            index.name: tuple(model._meta.get_field(field.lstrip("-")).column for field in index.fields)
            for app, _ in BEFORE for model in apps.get_app_config(app).get_models() for index in model._meta.indexes
        }
        user = get_user_model().objects.create_user("kim", "example@example.com", "pw")
        receipt = ActionReceipt.objects.create(user=user, action="a", params={"a": 1})
        saved = ActionReceipt.objects.filter(pk=receipt.pk).values().get()

        self._migrate(BEFORE)
        self.assertLessEqual(OLD_NAMES, set(self._indexes()))

        self._latest()
        now = self._indexes()
        self.assertEqual({name: now.get(name) for name in wanted}, wanted)
        self.assertEqual(OLD_NAMES & set(now), set())
        rows = ActionReceipt.objects.filter(pk=receipt.pk)
        self.assertEqual(rows.values().get(), saved)
        with self.assertRaises(DatabaseError), transaction.atomic():
            rows.update(reason="edited")
