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

    def _connect_in_thread(self, *, close, name='kazi-leak-worker'):
        made = []

        def work():
            wrapper = _file_wrapper(self.path)
            made.append(wrapper)
            wrapper.connect()
            if close:
                wrapper.close()

        _in_thread(work, name)
        return made[0]

    def test_a_worker_connection_never_closed_is_reported_and_then_closed(self):
        wrapper = self._connect_in_thread(close=False)
        self.assertIsNotNone(wrapper.connection)

        leaks = self.tracker.take_leaks(wait_seconds=0)

        self.assertEqual(leaks, [(ALIAS, 'kazi-leak-worker')])
        self.assertIsNone(wrapper.connection)

    def test_a_worker_connection_closed_in_the_thread_is_not_reported(self):
        self._connect_in_thread(close=True)

        self.assertEqual(self.tracker.take_leaks(wait_seconds=0), [])

    def test_a_worker_still_on_its_way_to_closing_is_waited_for(self):
        connected = threading.Event()
        release = threading.Event()

        def work():
            wrapper = _file_wrapper(self.path)
            wrapper.connect()
            connected.set()
            release.wait(10)
            wrapper.close()

        thread = threading.Thread(target=work, name='kazi-closing-worker')
        thread.start()
        self.addCleanup(thread.join, 10)
        self.addCleanup(release.set)
        self.assertTrue(connected.wait(10))
        real_sleep = runner.time.sleep

        def first_poll_releases_the_worker(seconds):
            release.set()
            thread.join(10)
            real_sleep(seconds)

        with patch.object(runner.time, 'sleep', side_effect=first_poll_releases_the_worker) as polled:
            leaks = self.tracker.take_leaks(wait_seconds=10)

        self.assertTrue(polled.called)
        self.assertEqual(leaks, [])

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
