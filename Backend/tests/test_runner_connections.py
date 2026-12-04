"""The test runner fails the test that leaves a worker-thread DB connection open."""
import os
import shutil
import tempfile
import threading
import unittest
from unittest.mock import patch

from asgiref.sync import SyncToAsync
from django.db import connections
from django.db.backends.sqlite3.base import DatabaseWrapper as SQLiteWrapper
from django.test import SimpleTestCase

from tests import runner
from tests.runner import WorkerConnectionLeak, WorkerConnectionTracker, _tracking_result_class

ALIAS = 'leakcheck'


def _file_wrapper(path):
    # A file database: Django ignores close() on an in-memory one.
    settings = connections.configure_settings({
        'default': {},
        ALIAS: {'ENGINE': 'django.db.backends.sqlite3', 'NAME': path},
    })[ALIAS]
    return SQLiteWrapper(settings, alias=ALIAS)


def _in_thread(fn, name):
    errors = []

    def run():
        try:
            fn()
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=run, name=name)
    thread.start()
    thread.join(timeout=10)
    if thread.is_alive():
        raise AssertionError(f'{name} did not finish')
    if errors:
        raise errors[0]


class WorkerConnectionTrackerTests(SimpleTestCase):
    def setUp(self):
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        self.path = os.path.join(folder, 'leak.sqlite3')
        self.tracker = WorkerConnectionTracker()
        self.tracker.install()
        self.addCleanup(self.tracker.uninstall)
        self.tracker.reset()

    def _connect_in_thread(self, *, close, name='kazi-leak-worker', path=None):
        made = []

        def work():
            wrapper = _file_wrapper(path or self.path)
            made.append(wrapper)
            wrapper.connect()
            if close:
                wrapper.close()

        _in_thread(work, name)
        return made[0]

    def _stalled_worker(self, name, *, close_on_release):
        """A live thread holding an open connection until ``release`` is set."""
        connected = threading.Event()
        release = threading.Event()
        made = []

        def work():
            wrapper = _file_wrapper(self.path)
            made.append(wrapper)
            wrapper.connect()
            connected.set()
            release.wait(10)
            if close_on_release:
                wrapper.close()

        thread = threading.Thread(target=work, name=name)
        thread.start()
        self.addCleanup(thread.join, 10)
        self.addCleanup(release.set)
        self.assertTrue(connected.wait(10))
        return made[0], thread, release

    def test_a_worker_connection_never_closed_is_reported_and_then_closed(self):
        wrapper = self._connect_in_thread(close=False)
        self.assertIsNotNone(wrapper.connection)

        leaks = self.tracker.take_leaks(wait_seconds=0)

        self.assertEqual([(alias, name) for alias, name, _where in leaks], [(ALIAS, 'kazi-leak-worker')])
        self.assertIsNone(wrapper.connection)

    def test_the_report_names_the_code_that_opened_the_connection(self):
        self._connect_in_thread(close=False)

        [(_alias, _name, where)] = self.tracker.take_leaks(wait_seconds=0)

        self.assertIn('test_runner_connections.py', where)
        self.assertIn('in work', where)

    def test_a_worker_connection_closed_in_the_thread_is_not_reported(self):
        self._connect_in_thread(close=True)

        self.assertEqual(self.tracker.take_leaks(wait_seconds=0), [])

    def test_a_worker_still_on_its_way_to_closing_is_waited_for(self):
        _wrapper, thread, release = self._stalled_worker('kazi-closing-worker', close_on_release=True)

        def first_poll_releases_the_worker(seconds):
            release.set()
            thread.join(10)

        with patch.object(runner, '_sleep', side_effect=first_poll_releases_the_worker) as polled:
            leaks = self.tracker.take_leaks(wait_seconds=10)

        self.assertTrue(polled.called)
        self.assertEqual(leaks, [])

    def test_a_thread_that_has_exited_is_not_waited_for(self):
        self._connect_in_thread(close=False)

        with patch.object(runner, '_sleep') as polled:
            leaks = self.tracker.take_leaks(wait_seconds=10)

        self.assertEqual(len(leaks), 1)
        self.assertFalse(polled.called)

    def test_a_live_threads_connection_is_reported_but_not_closed_under_it(self):
        wrapper, thread, release = self._stalled_worker('kazi-busy-worker', close_on_release=False)

        leaks = self.tracker.take_leaks(wait_seconds=0)

        self.assertEqual([name for _alias, name, _where in leaks], ['kazi-busy-worker'])
        self.assertIsNotNone(wrapper.connection)
        release.set()
        thread.join(10)
        runner._close_from_here(wrapper)

    def test_a_connection_closed_inside_an_atomic_block_counts_as_closed(self):
        made = []

        def work():
            wrapper = _file_wrapper(self.path)
            made.append(wrapper)
            wrapper.connect()
            # Django's close() inside an atomic block closes the socket but
            # keeps the connection object and sets closed_in_transaction.
            wrapper.in_atomic_block = True
            wrapper.close()

        _in_thread(work, 'kazi-atomic-worker')
        wrapper = made[0]
        self.assertTrue(wrapper.closed_in_transaction)
        self.assertIsNotNone(wrapper.connection)

        self.assertEqual(self.tracker.take_leaks(wait_seconds=0), [])

    def test_an_in_memory_sqlite_connection_is_exempt(self):
        wrapper = self._connect_in_thread(close=False, path=':memory:')
        self.addCleanup(lambda: wrapper.connection and wrapper.connection.close())

        self.assertEqual(self.tracker.take_leaks(wait_seconds=0), [])

    def test_the_shared_sync_to_async_thread_is_left_alone(self):
        def connect():
            wrapper = _file_wrapper(self.path)
            wrapper.connect()
            return wrapper

        wrapper = SyncToAsync.single_thread_executor.submit(connect).result(timeout=10)
        self.addCleanup(lambda: SyncToAsync.single_thread_executor.submit(wrapper.close).result(timeout=10))

        self.assertEqual(self.tracker.take_leaks(wait_seconds=0), [])
        self.assertIsNotNone(wrapper.connection)

    def test_a_connection_opened_on_the_main_thread_is_not_tracked(self):
        wrapper = _file_wrapper(self.path)
        wrapper.connect()
        self.addCleanup(wrapper.close)

        self.assertEqual(self.tracker.take_leaks(wait_seconds=0), [])

    def test_nothing_is_recorded_outside_a_test(self):
        self.tracker.take_leaks(wait_seconds=0)
        wrapper = self._connect_in_thread(close=False, name='kazi-straggler')
        self.addCleanup(runner._close_from_here, wrapper)

        self.assertEqual(self.tracker.take_leaks(wait_seconds=0), [])


class LeakFailsTheTestTests(SimpleTestCase):
    """The runner's result class fails the test that made the leak."""

    def _run(self, leak):
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        path = os.path.join(folder, 'leak.sqlite3')
        tracker = WorkerConnectionTracker()
        tracker.install()
        self.addCleanup(tracker.uninstall)

        class Inner(unittest.TestCase):
            def test_uses_a_worker_thread(self):
                def work():
                    wrapper = _file_wrapper(path)
                    wrapper.connect()
                    if not leak:
                        wrapper.close()

                _in_thread(work, 'kazi-inner-worker')

        result = _tracking_result_class(unittest.TestResult, tracker)()
        with patch.object(runner, 'WORKER_CLOSE_WAIT_SECONDS', 0):
            Inner('test_uses_a_worker_thread').run(result)
        return result

    def test_a_leaking_test_fails_and_names_the_thread(self):
        result = self._run(leak=True)

        self.assertEqual(result.testsRun, 1)
        self.assertEqual(result.errors, [])
        self.assertEqual(len(result.failures), 1)
        message = result.failures[0][1]
        self.assertIn(WorkerConnectionLeak.__name__, message)
        self.assertIn("'leakcheck' on thread 'kazi-inner-worker'", message)

    def test_a_test_that_closes_its_worker_connection_passes(self):
        result = self._run(leak=False)

        self.assertEqual(result.testsRun, 1)
        self.assertTrue(result.wasSuccessful(), result.errors)
