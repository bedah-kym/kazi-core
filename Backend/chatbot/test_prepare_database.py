"""Containers that start together prepare the database one at a time (#526)."""
import threading
from unittest import skipUnless
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test import SimpleTestCase, TestCase

from chatbot.management.commands import prepare_database as P


class _FakeLock:
    """A Postgres connection that notes its statements and gets the lock on try ``free_on``."""

    def __init__(self, done, free_on):
        self.done, self.free_on, self.tries = done, free_on, 0

    def cursor(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.tries += "try_advisory" in sql
        self.done.append("try" if "try_advisory" in sql else sql)

    def fetchone(self):
        return [self.tries >= self.free_on]

    def close(self):
        self.done.append("closed")


BEGIN = ["BEGIN", "SET LOCAL idle_in_transaction_session_timeout = 0", "try"]


class PrepareDatabaseTests(SimpleTestCase):
    def _run(self, vendor="postgresql", free_on=1, fail=None):
        done = []

        def step(name, **options):
            done.append(name)
            if name == fail:
                raise CommandError("broken")

        with patch.object(P, "connection") as main, patch.object(P, "call_command", step), \
                patch.object(P, "_lock_connection", lambda: _FakeLock(done, free_on)), \
                patch.object(P.time, "sleep", lambda seconds: done.append("sleep")):
            main.vendor = vendor
            try:
                call_command("prepare_database")
            except CommandError as exc:
                done.append(str(exc))
        return done

    def test_the_lock_is_held_until_both_steps_are_done(self):
        self.assertEqual(self._run(), [*BEGIN, "migrate", "seed_kazi", "closed"])

    def test_a_container_that_comes_second_waits_and_holds_nothing_open(self):
        waiting = [*BEGIN, "ROLLBACK", "sleep"]
        self.assertEqual(self._run(free_on=3), [*waiting, *waiting, *BEGIN, "migrate", "seed_kazi", "closed"])

    def test_it_stops_waiting_and_does_not_migrate_without_the_lock(self):
        with patch.object(P, "WAIT_SECONDS", 0):
            done = self._run(free_on=99)
        self.assertEqual(done, [
            *BEGIN, "ROLLBACK", "closed", "Another container is still preparing the database after 15 minutes.",
        ])

    def test_a_failed_migration_stops_the_start_and_frees_the_lock(self):
        self.assertEqual(self._run(fail="migrate"), [*BEGIN, "migrate", "closed", "broken"])

    def test_sqlite_needs_no_lock(self):
        self.assertEqual(self._run(vendor="sqlite"), ["migrate", "seed_kazi"])


@skipUnless(connection.vendor == "postgresql", "needs Postgres")
class PrepareDatabaseLockTests(TestCase):
    def test_a_second_container_waits_for_the_first(self):
        refused, second_in = threading.Event(), threading.Event()

        def second():
            with P.one_at_a_time():
                second_in.set()

        def wait(seconds):
            refused.set()
            threading.Event().wait(0.05)

        thread = threading.Thread(target=second, daemon=True)
        with patch.object(P.time, "sleep", wait):
            with P.one_at_a_time():
                thread.start()
                self.assertTrue(refused.wait(10))
                self.assertFalse(second_in.is_set())
            self.assertTrue(second_in.wait(10))
            thread.join(10)
