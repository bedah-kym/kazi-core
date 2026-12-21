"""The database refuses every edit of a saved action receipt (#450).

The one edit it allows is clearing ``room_id`` alone, which deleting a room does.
SQLite drops a trigger without a warning when a later migration rebuilds this table:
such a migration must create both SQLite triggers again.
"""
from django.db import migrations

TABLE = "orchestration_actionreceipt"
REFUSED = "action receipts are append-only"
# SQLite can't compare whole rows, so it names every column except room_id.
COLUMNS = (
    "id", "user_id", "action", "service", "params", "result", "status",
    "reversible", "undo_action", "undo_params", "reason", "created_at",
)

POSTGRES = f"""
CREATE FUNCTION kazi_receipt_refuse_update() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION '{REFUSED}' USING ERRCODE = 'integrity_constraint_violation';
END $$;
CREATE TRIGGER kazi_receipt_append_only BEFORE UPDATE ON {TABLE} FOR EACH ROW
WHEN (NEW.room_id IS NOT NULL OR to_jsonb(NEW) - 'room_id' IS DISTINCT FROM to_jsonb(OLD) - 'room_id')
EXECUTE FUNCTION kazi_receipt_refuse_update();
"""
POSTGRES_UNDO = f"""
DROP TRIGGER kazi_receipt_append_only ON {TABLE};
DROP FUNCTION kazi_receipt_refuse_update();
"""
SQLITE = (
    f"CREATE TRIGGER kazi_receipt_append_only BEFORE UPDATE OF {', '.join(COLUMNS)} ON {TABLE} "
    f"BEGIN SELECT RAISE(ABORT, '{REFUSED}'); END",
    f"CREATE TRIGGER kazi_receipt_room_only_cleared BEFORE UPDATE OF room_id ON {TABLE} "
    "WHEN NEW.room_id IS NOT NULL "
    f"BEGIN SELECT RAISE(ABORT, '{REFUSED}'); END",
)
SQLITE_UNDO = (
    "DROP TRIGGER kazi_receipt_append_only",
    "DROP TRIGGER kazi_receipt_room_only_cleared",
)


def _run(postgres, sqlite):
    def run(apps, schema_editor):
        vendor = schema_editor.connection.vendor
        if vendor == "postgresql":
            schema_editor.execute(postgres, params=None)
        elif vendor == "sqlite":
            for statement in sqlite:
                schema_editor.execute(statement, params=None)
        else:
            raise NotImplementedError(f"No receipt trigger for {vendor}: Kazi supports PostgreSQL and SQLite")
    return run


class Migration(migrations.Migration):

    dependencies = [("orchestration", "0007_turn_stream_seq")]

    operations = [
        migrations.RunPython(_run(POSTGRES, SQLITE), _run(POSTGRES_UNDO, SQLITE_UNDO)),
    ]
