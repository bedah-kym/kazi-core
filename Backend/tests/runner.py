import asyncio
import os
import threading
import time
import traceback
import unittest

from django.test.runner import DiscoverRunner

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


class KaziDiscoverRunner(DiscoverRunner):
    default_test_labels = DEFAULT_TEST_LABELS

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.connection_tracker = WorkerConnectionTracker()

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

    def teardown_test_environment(self, **kwargs):
        self.connection_tracker.uninstall()
        super().teardown_test_environment(**kwargs)

    def teardown_databases(self, old_config, **kwargs):
        _close_sync_worker_connections()
        return super().teardown_databases(old_config, **kwargs)
