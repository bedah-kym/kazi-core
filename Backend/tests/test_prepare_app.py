"""Tests for prepare_app.py: containers that start together prepare the database one at a time."""
from __future__ import annotations

import importlib.util
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import quote

from django.db import connection
from django.test import SimpleTestCase, TestCase

REPO_ROOT = Path(__file__).resolve().parents[2]


def _load():
    spec = importlib.util.spec_from_file_location("prepare_app_under_test", REPO_ROOT / "prepare_app.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


P = _load()


class PrepareAppTests(SimpleTestCase):
    def _run_main(self, url, codes=()):
        """Run main() and return its exit code and everything it did, in order."""
        done, codes = [], iter(codes)

        class Connection:
            def execute(self, sql, params=None):
                done.append(sql.split("(")[0] if "advisory" in sql else sql)

            def close(self):
                done.append("closed")

        def connect(address, **kwargs):
            done.append(address)
            return Connection()

        def run(argv, cwd):
            done.append(argv[2])
            return SimpleNamespace(returncode=next(codes, 0))

        with patch.dict("os.environ", {"DATABASE_URL": url}), \
                patch.object(P.psycopg, "connect", connect), patch.object(P.subprocess, "run", run):
            return P.main(), done

    def test_the_lock_is_held_from_the_first_step_to_the_last(self):
        code, done = self._run_main("postgresql://kazi:fake-token@db:5432/kazi?pgbouncer=true")
        self.assertEqual(code, 0)
        self.assertEqual(done, [
            "postgresql://kazi:fake-token@db:5432/kazi",
            "SET LOCAL lock_timeout = '15min'",
            "SELECT pg_advisory_xact_lock",
            "migrate", "seed_kazi", "collectstatic",
            "closed",
        ])

    def test_a_failed_step_stops_the_container_and_frees_the_lock(self):
        code, done = self._run_main("postgresql://db/kazi", codes=[0, 3])
        self.assertEqual(code, 3)
        self.assertEqual(done[-3:], ["migrate", "seed_kazi", "closed"])

    def test_sqlite_needs_no_lock(self):
        code, done = self._run_main("sqlite:///db.sqlite3")
        self.assertEqual((code, done), (0, ["migrate", "seed_kazi", "collectstatic"]))

    def test_every_container_goes_through_it(self):
        script = (REPO_ROOT / "entrypoint.sh").read_text(encoding="utf-8")
        self.assertIn("python /app/prepare_app.py", script)
        self.assertNotIn("manage.py migrate", script)


@unittest.skipUnless(connection.vendor == "postgresql", "needs Postgres")
class PrepareAppLockTests(TestCase):
    def test_a_second_container_waits_for_the_first(self):
        s = connection.settings_dict
        url = (f"postgresql://{quote(s['USER'], safe='')}:{quote(s['PASSWORD'], safe='')}"
               f"@{s['HOST'] or 'localhost'}:{s['PORT'] or 5432}/{s['NAME']}")
        second_in = threading.Event()

        def second():
            with P.one_at_a_time(url):
                second_in.set()

        thread = threading.Thread(target=second, daemon=True)
        with P.one_at_a_time(url):
            thread.start()
            self._wait_until_blocked()
            self.assertFalse(second_in.is_set())
        self.assertTrue(second_in.wait(10))
        thread.join(10)

    def _wait_until_blocked(self):
        for _ in range(200):
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted "
                    "AND ((classid::bigint << 32) | objid::bigint) = %s", [P.LOCK_KEY])
                if cursor.fetchone()[0]:
                    return
            threading.Event().wait(0.05)
        self.fail("the second container never waited for the lock")
