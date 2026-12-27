"""The saved test database that scripts/gate.py starts its checks from (tests/runner.py)."""
import importlib.util
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase

BACKEND = Path(__file__).resolve().parents[1]
MIGRATED = f"{__name__}.EveryMigrationTests.test_every_migration_is_applied"


def _load_gate():
    spec = importlib.util.spec_from_file_location("gate_for_saved_database", BACKEND.parent / "scripts" / "gate.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _contents(path):
    """The schema and every row, without the moment each migration was applied."""
    database = sqlite3.connect(path)
    try:
        database.execute("UPDATE django_migrations SET applied = ''")
        return list(database.iterdump())
    finally:
        database.close()


class EveryMigrationTests(TestCase):
    def test_every_migration_is_applied(self):
        """The gate runs this test while it saves the database, and again from the copy."""
        self.fail("throwaway branch: every check builds its own database")
        executor = MigrationExecutor(connection)
        self.assertEqual(executor.migration_plan(executor.loader.graph.leaf_nodes()), [])


class SavedDatabaseTests(unittest.TestCase):
    """Real test runs in processes of their own, as the gate starts them."""

    @classmethod
    def setUpClass(cls):
        cls.gate = _load_gate()
        if cls.gate.env_file_present(BACKEND):
            raise unittest.SkipTest("settings load this checkout's env file, so these runs could leave the sandbox")
        cls.folder = Path(tempfile.mkdtemp(prefix="saved-database-"))
        cls.addClassCleanup(shutil.rmtree, cls.folder, True)
        cls.saved = cls.folder / "saved.sqlite3"
        cls.first = cls._run(KAZI_TEST_DB_SAVE=str(cls.saved))

    @classmethod
    def _run(cls, **env):
        kind, _, out = cls.gate.run_tests(str(BACKEND), [MIGRATED], timeout=300, env=env)
        return kind, out

    def test_the_gate_names_a_test_that_exists(self):
        self.assertEqual(self.gate.SAVED_DATABASE_TEST, MIGRATED)

    def test_a_run_from_the_copy_has_what_a_migrated_database_has(self):
        self.assertEqual(self.first[0], "pass", self.first[1])
        again = self.folder / "again.sqlite3"
        kind, out = self._run(KAZI_TEST_DB_COPY=str(self.saved), KAZI_TEST_DB_SAVE=str(again))
        self.assertEqual(kind, "pass", out)
        self.assertFalse(again.exists(), "a run from a copy never saves")
        rebuilt = self.folder / "rebuilt.sqlite3"
        self.assertEqual(self._run(KAZI_TEST_DB_SAVE=str(rebuilt))[0], "pass")
        contents = _contents(self.saved)
        self.assertTrue(any("CREATE TRIGGER" in line for line in contents))
        self.assertEqual(contents, _contents(rebuilt))

    def test_a_run_really_starts_from_the_copy(self):
        empty = self.folder / "empty.sqlite3"
        sqlite3.connect(empty).close()
        empty.touch()
        kind, out = self._run(KAZI_TEST_DB_COPY=str(empty))
        self.assertEqual(kind, "fail", out)

    def test_a_missing_copy_means_a_normal_database_and_is_not_created(self):
        missing = self.folder / "missing.sqlite3"
        kind, out = self._run(KAZI_TEST_DB_COPY=str(missing))
        self.assertEqual(kind, "pass", out)
        self.assertFalse(missing.exists())
