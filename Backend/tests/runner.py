import asyncio
import os
import sqlite3
import threading
import time
import traceback
import unittest
from pathlib import Path
from unittest import mock

from django.test.runner import DiscoverRunner, ParallelTestSuite, _init_worker

DEFAULT_TEST_LABELS = (
    'orchestration',
    'workflows',
    'chatbot',
    'travel',
    'notifications',
    'users',
    'payments',
    'Api',
    'tests',
)

# How long a test's worker threads get to close their connections after the
# test body returns: a helper that closes in ``finally`` may still be running.
WORKER_CLOSE_WAIT_SECONDS = 5.0


def _close_sync_worker_connections():
    """Close DB connections held by asgiref's long-lived executor thread.

    ``asgiref.sync.sync_to_async`` runs thread-sensitive code in a single
    module-level thread that lives until process exit. Any ORM call made
    through it leaves a Postgres session open there, which fails the test
    teardown with "database is being accessed by other users" when the
    runner tries to DROP the test database.
    """
    from asgiref.sync import sync_to_async
    from django.db import connections

    async def _close():
        await sync_to_async(connections.close_all)()

    asyncio.run(_close())


class WorkerConnectionLeak(AssertionError):
    pass


_sleep = time.sleep
_RUNNER_FILE = os.path.abspath(__file__)


def _is_open(wrapper) -> bool:
    raw = wrapper.connection
    return raw is not None and not wrapper.closed_in_transaction and not getattr(raw, 'closed', False)


def _close_from_here(wrapper):
    wrapper.inc_thread_sharing()
    try:
        wrapper.close()
    finally:
        wrapper.dec_thread_sharing()


def _close_is_ignored(wrapper) -> bool:
    # Django ignores close() on an in-memory SQLite database (closing would
    # destroy it), so a worker thread there cannot close and cannot leak.
    return wrapper.vendor == 'sqlite' and wrapper.is_in_memory_db()


def _shared_sync_threads():
    from asgiref.sync import SyncToAsync

    return set(getattr(SyncToAsync.single_thread_executor, '_threads', ()))


def _opened_from():
    """The innermost project frame that opened the connection, as file:line in function."""
    for frame in reversed(traceback.extract_stack(limit=60)):
        name = os.path.abspath(frame.filename)
        if name == _RUNNER_FILE or 'site-packages' in name or f'{os.sep}Backend{os.sep}' not in name:
            continue
        return f'{name.split(os.sep + "Backend" + os.sep, 1)[1]}:{frame.lineno} in {frame.name}'
    return 'unknown'


class WorkerConnectionTracker:
    """Records DB connections opened off the main thread during one test.

    Django stores connections in a contextvar-backed ``Local``. A connection a
    worker thread opens and never closes is left in a context nobody can reach;
    only the cyclic garbage collector closes it, at a moment nobody chooses.
    When that has not happened by the end of the run, Postgres refuses to drop
    the test database ("is being accessed by other users"). Checking each test
    names the test that leaked instead of failing the whole run at teardown.

    It records only between ``reset()`` and ``take_leaks()``, so it holds no
    connection outside a test, and nothing in parallel workers.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._opened = []
        self._recording = False
        self._original_connect = None

    def install(self):
        from django.db.backends.base.base import BaseDatabaseWrapper

        original = BaseDatabaseWrapper.connect
        tracker = self

        def connect(wrapper, *args, **kwargs):
            result = original(wrapper, *args, **kwargs)
            thread = threading.current_thread()
            if tracker._recording and thread is not threading.main_thread():
                where = _opened_from()
                with tracker._lock:
                    if tracker._recording:
                        tracker._opened.append((wrapper, thread, where))
            return result

        self._original_connect = original
        BaseDatabaseWrapper.connect = connect

    def uninstall(self):
        from django.db.backends.base.base import BaseDatabaseWrapper

        if self._original_connect is not None:
            BaseDatabaseWrapper.connect = self._original_connect
            self._original_connect = None

    def reset(self):
        """Start recording for one test."""
        with self._lock:
            self._opened = []
            self._recording = True

    def take_leaks(self, wait_seconds=None):
        """Stop recording; return ``(alias, thread name, opened from)`` per connection left open.

        Waits up to ``wait_seconds`` in total for live threads that are still
        on their way to closing. A leak whose thread has exited is closed after
        it is reported, so one leak fails one test rather than the database
        drop. A live thread's connection is left alone: it may be mid-query.
        """
        if wait_seconds is None:
            wait_seconds = WORKER_CLOSE_WAIT_SECONDS
        with self._lock:
            opened, self._opened = self._opened, []
            self._recording = False
        shared = _shared_sync_threads()
        deadline = time.monotonic() + wait_seconds
        leaks = []
        for wrapper, thread, where in opened:
            if thread in shared or _close_is_ignored(wrapper):
                continue
            while _is_open(wrapper) and thread.is_alive() and time.monotonic() < deadline:
                _sleep(0.01)
            if not _is_open(wrapper):
                continue
            leaks.append((wrapper.alias, thread.name, where))
            if not thread.is_alive():
                try:
                    _close_from_here(wrapper)
                except Exception:
                    pass
        return leaks


def _leak_check(tracker):
    def check():
        leaks = tracker.take_leaks()
        if leaks:
            described = '; '.join(
                f'{alias!r} on thread {name!r}, opened at {where}' for alias, name, where in leaks
            )
            raise WorkerConnectionLeak(
                f'DB connection(s) opened on a worker thread were never closed: {described}. '
                'Close the connection in the thread (connection.close() in a finally) or '
                'patch below the helper that does.'
            )
    return check


def _tracking_result_class(base, tracker):
    class WorkerConnectionCheckingResult(base):
        def startTest(self, test):
            tracker.reset()
            if hasattr(test, 'addCleanup'):
                # Added before setUp, so it runs after every cleanup the test adds.
                test.addCleanup(_leak_check(tracker))
            super().startTest(test)

    return WorkerConnectionCheckingResult


# SQLite caps a compound SELECT at 500 terms by default.
_EXISTS_CHUNK = 100


class FastFlush:
    """A TransactionTestCase teardown that leaves every table as Django's flush does, faster.

    Django's flush truncates every table and re-runs post_migrate (content types, permissions,
    the default site) after each TransactionTestCase test; on Postgres that is most of the suite's
    time. The first teardown per database runs the real flush and records what it leaves: the
    baseline. Later teardowns delete rows only from the non-baseline tables a test filled, in one
    transaction. Anything else runs the real flush: no baseline yet, a baseline table that changed,
    a different set of installed apps, a delete that fails, ``available_apps`` or ``serialized_rollback``.
    """

    def __init__(self):
        self._baseline = {}
        self._apps = {}
        self._original = None

    def install(self):
        from django.test import TransactionTestCase

        self._original = TransactionTestCase._fixture_teardown
        fast = self

        def _fixture_teardown(test):
            if test.available_apps is not None or test.serialized_rollback:
                return fast._original(test)
            aliases = list(test._databases_names(include_mirrors=False))
            if all(fast.flush(alias) for alias in aliases):
                _clear_post_migrate_caches()
                return None
            fast._original(test)
            for alias in aliases:
                fast.snapshot(alias)
            return None

        _fixture_teardown.installed_by_fast_flush = True
        TransactionTestCase._fixture_teardown = _fixture_teardown

    def uninstall(self):
        from django.test import TransactionTestCase

        if self._original is not None:
            TransactionTestCase._fixture_teardown = self._original
            self._original = None
        self._baseline.clear()
        self._apps.clear()

    def snapshot(self, alias):
        """Record what the real flush left in ``alias``."""
        from django.db import DatabaseError, connections

        connection = connections[alias]
        try:
            self._apps[alias] = _installed_apps()
            self._baseline[alias] = {table: _rows(connection, table) for table in _filled(connection)}
        except DatabaseError:
            self._baseline.pop(alias, None)
            self._apps.pop(alias, None)

    def flush(self, alias):
        """Empty the tables a test filled; return False when only the real flush will do."""
        from django.db import DatabaseError, connections, transaction

        baseline = self._baseline.get(alias)
        if baseline is None:
            return False
        # Post_migrate seeds the baseline tables for the installed apps only. Snapshot records
        # the apps with every baseline; the guard above is what catches a missing baseline.
        installed = _installed_apps()
        if self._apps.get(alias, installed) != installed:
            return False
        connection = connections[alias]
        try:
            filled = _filled(connection)
            if any(_rows(connection, table) != rows for table, rows in baseline.items()):
                return False
            with transaction.atomic(using=alias), connection.cursor() as cursor:
                for table in sorted(filled):
                    if table not in baseline:
                        # Django names its FKs DEFERRABLE INITIALLY DEFERRED, so the order is free.
                        cursor.execute(
                            'DELETE FROM ' + connection.ops.quote_name(table)  # nosec B608 - table from Django introspection
                        )
        except DatabaseError:
            return False
        return True


def _clear_post_migrate_caches():
    # The real flush re-creates content types and the default site through post_migrate,
    # which clears both caches; a test may have left an unsaved change in either.
    from django.contrib.contenttypes.models import ContentType
    from django.contrib.sites.models import Site

    ContentType.objects.clear_cache()
    Site.objects.clear_cache()


def _installed_apps():
    from django.apps import apps

    return tuple(config.name for config in apps.get_app_configs())


def _filled(connection):
    """Every Django table in ``connection`` that holds at least one row."""
    tables = sorted(connection.introspection.django_table_names(only_existing=True, include_views=False))
    filled = []
    with connection.cursor() as cursor:
        for start in range(0, len(tables), _EXISTS_CHUNK):
            chunk = tables[start:start + _EXISTS_CHUNK]
            sql = ' UNION ALL '.join(
                f'SELECT {start + i} WHERE EXISTS (SELECT 1 FROM {connection.ops.quote_name(table)})'  # nosec B608 - Django tables
                for i, table in enumerate(chunk)
            )
            cursor.execute(sql)
            filled.extend(tables[row[0]] for row in cursor.fetchall())
    return set(filled)


def _rows(connection, table):
    with connection.cursor() as cursor:
        cursor.execute('SELECT * FROM ' + connection.ops.quote_name(table))  # nosec B608 - table from Django introspection
        return sorted(cursor.fetchall(), key=repr)


def _init_worker_with_fast_flush(*args, **kwargs):
    """A parallel worker's setup: a spawned worker gets none of the runner's patches, a forked one has them."""
    from django.test import TransactionTestCase

    _init_worker(*args, **kwargs)
    if not getattr(TransactionTestCase._fixture_teardown, 'installed_by_fast_flush', False):
        FastFlush().install()


class _FastFlushParallelTestSuite(ParallelTestSuite):
    init_worker = _init_worker_with_fast_flush


def _migrate_through_a_file(original, copy_from, save_to):
    """A ``call_command`` whose ``migrate`` starts from a saved database, or saves the one it built.

    Only for an in-memory SQLite database: the copy has its schema, its rows and its applied migrations.
    ``copy_from`` is only ever read, so a run on changed code can never alter it.
    """
    def call_command(name, *args, **kwargs):
        from django.db import DEFAULT_DB_ALIAS, connections

        alias = kwargs.get('database', DEFAULT_DB_ALIAS)
        connection = connections[alias]
        if name != 'migrate' or alias != DEFAULT_DB_ALIAS or not _close_is_ignored(connection):
            return original(name, *args, **kwargs)
        connection.ensure_connection()
        if copy_from and os.path.exists(copy_from):
            _copy_sqlite(copy_from, connection.connection)
            return None
        original(name, *args, **kwargs)
        if save_to:
            _save_sqlite(connection.connection, save_to)
        return None

    return call_command


def _copy_sqlite(path, target):
    source = sqlite3.connect(f'{Path(path).resolve().as_uri()}?mode=ro', uri=True)
    try:
        source.backup(target)
    finally:
        source.close()


def _save_sqlite(source, path):
    target = sqlite3.connect(path)
    try:
        source.backup(target)
    finally:
        target.close()


class KaziDiscoverRunner(DiscoverRunner):
    default_test_labels = DEFAULT_TEST_LABELS
    parallel_test_suite = _FastFlushParallelTestSuite

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.connection_tracker = WorkerConnectionTracker()
        self.fast_flush = FastFlush()

    def run_tests(self, test_labels=None, extra_tests=None, **kwargs):
        return super().run_tests(
            list(test_labels) if test_labels else list(self.default_test_labels),
            extra_tests=extra_tests,
            **kwargs,
        )

    def get_resultclass(self):
        base = super().get_resultclass() or unittest.TextTestResult
        return _tracking_result_class(base, self.connection_tracker)

    def setup_test_environment(self, **kwargs):
        super().setup_test_environment(**kwargs)
        self.connection_tracker.install()
        self.fast_flush.install()

    def teardown_test_environment(self, **kwargs):
        self.fast_flush.uninstall()
        self.connection_tracker.uninstall()
        super().teardown_test_environment(**kwargs)

    def setup_databases(self, **kwargs):
        # Set only by scripts/gate.py, which runs one test per process and would migrate every time.
        copy_from, save_to = (os.environ.get(f'KAZI_TEST_DB_{use}') for use in ('COPY', 'SAVE'))
        if not (copy_from or save_to):
            return super().setup_databases(**kwargs)
        from django.core import management

        migrate = _migrate_through_a_file(management.call_command, copy_from, save_to)
        with mock.patch.object(management, 'call_command', migrate):
            return super().setup_databases(**kwargs)

    def teardown_databases(self, old_config, **kwargs):
        _close_sync_worker_connections()
        return super().teardown_databases(old_config, **kwargs)
