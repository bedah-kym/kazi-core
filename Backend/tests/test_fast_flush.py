"""The TransactionTestCase teardown leaves every table as Django's flush does (tests/runner.py)."""
from unittest.mock import Mock, patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.contrib.contenttypes.models import ContentType
from django.contrib.sessions.models import Session
from django.contrib.sites.models import Site
from django.core.management import call_command
from django.db import DatabaseError, connection
from django.db.backends.utils import CursorWrapper
from django.test import TransactionTestCase
from django.utils import timezone

from tests.runner import FastFlush, KaziDiscoverRunner, _filled, _init_worker_with_fast_flush, _rows


def _real_flush():
    call_command("flush", verbosity=0, interactive=False, reset_sequences=False)


def _state():
    return {table: _rows(connection, table) for table in _filled(connection)}


class FastFlushTests(TransactionTestCase):
    def setUp(self):
        _real_flush()
        self.after_real_flush = _state()
        self.fast = FastFlush()
        self.fast.snapshot("default")

    def _fill(self):
        user = get_user_model().objects.create_user(
            username="flush-probe", password="pw",  # nosec B106 - fake test credential
        )
        self.assertGreater(len(_filled(connection)), len(self.after_real_flush))
        return user

    def _fill_two_unrelated_tables(self):
        Group.objects.create(name="flush-probe")
        Session.objects.create(session_key="flush-probe", session_data="x", expire_date=timezone.now())
        self.assertEqual(_filled(connection) - set(self.after_real_flush), {"auth_group", "django_session"})

    def test_the_installed_teardown_runs_the_real_flush_once_then_matches_it(self):
        real = Mock(side_effect=lambda test: _real_flush())
        fast = FastFlush()
        with patch.object(TransactionTestCase, "_fixture_teardown", real):
            fast.install()
            try:
                self._fill()
                TransactionTestCase._fixture_teardown(self)
                after_real = _state()
                self._fill()
                TransactionTestCase._fixture_teardown(self)
            finally:
                fast.uninstall()
        self.assertEqual(real.call_count, 1)
        # Each real flush re-creates content types and permissions under new ids.
        self.assertEqual(_state(), after_real)

    def test_a_fast_flush_leaves_exactly_what_the_real_flush_left(self):
        self.assertTrue(self.after_real_flush, "the real flush leaves content types and permissions")
        self._fill()
        self.assertTrue(self.fast.flush("default"))
        self.assertEqual(_state(), self.after_real_flush)

    def test_a_changed_baseline_table_leaves_the_flush_to_django(self):
        self._fill()
        Permission.objects.filter(codename="add_user").delete()
        self.assertFalse(self.fast.flush("default"))
        self.assertTrue(get_user_model().objects.filter(username="flush-probe").exists())

    def test_an_emptied_baseline_table_leaves_the_flush_to_django(self):
        self._fill()
        Permission.objects.all().delete()
        self.assertFalse(self.fast.flush("default"))

    def test_a_different_set_of_installed_apps_leaves_the_flush_to_django(self):
        self._fill()
        with self.modify_settings(INSTALLED_APPS={"remove": ["django.contrib.sessions"]}):
            self.assertFalse(self.fast.flush("default"))
        self.assertTrue(get_user_model().objects.filter(username="flush-probe").exists())

    def test_no_baseline_yet_leaves_the_flush_to_django(self):
        self._fill()
        self.assertFalse(FastFlush().flush("default"))

    def test_a_delete_that_fails_rolls_back_and_leaves_the_flush_to_django(self):
        self._fill_two_unrelated_tables()
        before = _state()
        real_execute = CursorWrapper.execute
        deletes = []

        def failing_second_delete(cursor, sql, params=None):
            if sql.startswith("DELETE FROM"):
                deletes.append(sql)
                if "django_session" in sql:
                    raise DatabaseError("simulated")
            return real_execute(cursor, sql, params)

        with patch.object(CursorWrapper, "execute", failing_second_delete):
            self.assertFalse(self.fast.flush("default"))
        self.assertEqual(len(deletes), 2, "auth_group is deleted first, then django_session fails")
        self.assertEqual(_state(), before)


class FastFlushInstallTests(TransactionTestCase):
    def _teardown_with(self, *, available_apps=None, serialized_rollback=False, fast_result=True):
        fast = FastFlush()
        fast.install()
        self.addCleanup(fast.uninstall)
        test = Mock(available_apps=available_apps, serialized_rollback=serialized_rollback)
        test._databases_names.return_value = ["default"]
        # Scoped to the call, so uninstall puts back Django's teardown and not this Mock.
        with patch.object(fast, "_original") as original, patch.object(fast, "flush", return_value=fast_result), \
                patch.object(fast, "snapshot") as snapshot:
            TransactionTestCase._fixture_teardown(test)
        return original, snapshot

    def test_a_fast_flush_that_succeeds_skips_the_real_flush(self):
        original, snapshot = self._teardown_with()
        original.assert_not_called()
        snapshot.assert_not_called()

    def test_a_fast_teardown_clears_the_content_type_cache_as_the_real_flush_does(self):
        ContentType.objects.get_for_model(Permission)
        self.assertTrue(ContentType.objects._cache)
        self._teardown_with()
        self.assertEqual(ContentType.objects._cache, {})

    def test_a_fast_teardown_drops_an_unsaved_change_to_the_cached_site(self):
        site = Site.objects.get_current()
        site.domain = "changed.invalid"
        self.assertEqual(Site.objects.get_current().domain, "changed.invalid")
        self._teardown_with()
        self.assertEqual(Site.objects.get_current().domain, Site.objects.get(pk=site.pk).domain)

    def test_a_fast_flush_that_declines_runs_the_real_flush_and_records_its_result(self):
        original, snapshot = self._teardown_with(fast_result=False)
        original.assert_called_once()
        snapshot.assert_called_once_with("default")

    def test_available_apps_or_serialized_rollback_always_get_the_real_flush(self):
        for kwargs in ({"available_apps": ["chatbot"]}, {"serialized_rollback": True}):
            with self.subTest(**kwargs):
                original, _ = self._teardown_with(**kwargs)
                original.assert_called_once()

    def test_the_test_runner_installs_it_for_the_whole_run(self):
        self.assertIn("FastFlush.install", TransactionTestCase._fixture_teardown.__qualname__)

    def test_a_parallel_worker_installs_it_once(self):
        def plain_teardown(test):
            return None

        self.assertIs(KaziDiscoverRunner.parallel_test_suite.init_worker, _init_worker_with_fast_flush)
        with patch.object(TransactionTestCase, "_fixture_teardown", plain_teardown), \
                patch("tests.runner._init_worker") as django_init:
            _init_worker_with_fast_flush("counter")
            installed = TransactionTestCase._fixture_teardown
            _init_worker_with_fast_flush("counter")
            self.assertIn("FastFlush.install", installed.__qualname__)
            self.assertIs(TransactionTestCase._fixture_teardown, installed)
        self.assertEqual(django_init.call_count, 2)
        django_init.assert_called_with("counter")

    def test_uninstall_puts_back_the_teardown_it_replaced(self):
        before = TransactionTestCase._fixture_teardown
        fast = FastFlush()
        fast.install()
        self.assertIsNot(TransactionTestCase._fixture_teardown, before)
        fast.uninstall()
        self.assertIs(TransactionTestCase._fixture_teardown, before)
