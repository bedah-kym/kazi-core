import time
from contextlib import contextmanager

from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError
from django.db import connection

LOCK_KEY = 7_020_653_841  # any fixed number that nothing else in Kazi locks on
WAIT_SECONDS = 15 * 60


def _lock_connection():
    """A second connection: the first one is busy migrating."""
    second = connection.copy()
    second.settings_dict["OPTIONS"].pop("pool", None)
    return second


@contextmanager
def one_at_a_time():
    if connection.vendor != "postgresql":
        yield
        return
    lock = _lock_connection()
    deadline = time.monotonic() + WAIT_SECONDS
    try:
        with lock.cursor() as cursor:
            while True:
                # A transaction lock: behind a transaction pooler a session lock
                # would stay on a shared connection and block every later start.
                # Short tries, because a waiting query holds a snapshot, and
                # CREATE INDEX CONCURRENTLY in a migration would wait for it.
                cursor.execute("BEGIN")
                cursor.execute("SET LOCAL idle_in_transaction_session_timeout = 0")
                cursor.execute("SELECT pg_try_advisory_xact_lock(%s)", [LOCK_KEY])
                if cursor.fetchone()[0]:
                    break
                cursor.execute("ROLLBACK")
                if time.monotonic() >= deadline:
                    raise CommandError("Another container is still preparing the database after 15 minutes.")
                time.sleep(1)
            yield
    finally:
        lock.close()


class Command(BaseCommand):
    help = (
        "Migrate and create the Kazi bot user, in one container at a time. On an "
        "empty database, containers that start together would all create the same "
        "tables, and all but one would stop."
    )

    def handle(self, *args, **options):
        with one_at_a_time():
            call_command("migrate", interactive=False, verbosity=options["verbosity"])
            call_command("seed_kazi")
