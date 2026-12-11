#!/usr/bin/env python
"""Unit tests for the scheduler run loop (sipssert.tasks_list).

Regression tests for the scheduler stall: the run loop used to poll
windowed docker.events(since, until) calls on every iteration. The
`until` argument makes the docker daemon hold the HTTP stream open
until that wall-clock time is reached by the daemon itself, so any
clock skew between the host and the docker daemon (common with desktop
hypervisors after host sleep) blocked the whole scheduling loop, and
events whose timestamps follow the daemon clock were systematically
missed when filtered against host-clock windows. The loop also had a
broken throttle expression and never slept, hammering the daemon with
event requests hundreds of times per second.
"""

import os
import queue
import shutil
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch

import sipssert.tasks_list as tasks_list_module
from sipssert import logger
from sipssert.state import State
from sipssert.tasks_list import TasksList
from sipssert.testing import TestStatus

LOG_DIR = tempfile.mkdtemp(prefix="sipssert_test_")


def setUpModule():
    logger.init_logger({"file": os.path.join(LOG_DIR, "test.log"),
                        "level": "CRITICAL"}, None)


def tearDownModule():
    shutil.rmtree(LOG_DIR, ignore_errors=True)


class FakeEventStream:
    """A live docker events stream: yields the events put into it and
    blocks until closed, like docker-py's CancellableStream."""

    def __init__(self):
        self._queue = queue.Queue()

    def put(self, event):
        self._queue.put(event)

    def end(self):
        """Ends the stream, as if the daemon closed the connection."""
        self._queue.put(None)

    close = end

    def __iter__(self):
        return self

    def __next__(self):
        event = self._queue.get()
        if event is None:
            raise StopIteration
        return event


def make_tasks_list(defs, timeout=None):
    """Builds a real TasksList with a mocked docker controller."""
    ctrl = MagicMock()
    # a live events stream that stays open until closed
    ctrl.docker.events.return_value = FakeEventStream()
    # containers are created inside Task.run(): make them well-behaved mocks
    container = MagicMock()
    container.logs.return_value = b""
    container.attrs = {"State": {"ExitCode": 0}}
    ctrl.docker.containers.create.return_value = container
    cfg = {"tasks": defs}
    logs_dir = tempfile.mkdtemp(prefix="sipssert_test_")
    tasks = TasksList("tasks", "/test", logs_dir, cfg, ctrl,
                      None, None, {}, {}, "prefix", {})
    if timeout:
        tasks.set_timeout(timeout)
    return tasks, ctrl


def mock_container(exit_code=0):
    """A docker container mock as it looks after the task has started."""
    container = MagicMock()
    container.logs.return_value = b""
    container.attrs = {"State": {"ExitCode": exit_code}}
    return container


class TestEventStream(unittest.TestCase):

    def test_single_live_stream_without_time_window(self):
        tasks, ctrl = make_tasks_list([
            {"name": "t1", "image": "busybox"},
        ], timeout=0.3)
        tasks.run()
        self.assertEqual(ctrl.docker.events.call_count, 1,
                         "the run loop must consume one live events stream, "
                         "not open a new windowed stream per iteration")
        args, kwargs = ctrl.docker.events.call_args
        self.assertEqual(args, ())
        self.assertEqual(kwargs, {"decode": True})

    def test_empty_list_opens_no_stream(self):
        tasks, ctrl = make_tasks_list([])
        tasks.run()
        self.assertFalse(ctrl.docker.events.called,
                         "an empty task list (e.g. no init/cleanup tasks) "
                         "must not open an events stream")
        self.assertEqual(tasks.status, TestStatus.UNKN)

    def test_die_event_from_stream_finishes_task(self):
        tasks, _ = make_tasks_list([
            {"name": "t1", "image": "busybox"},
        ])
        task = tasks.get_task("t1")
        self.assertIsNotNone(task)
        task.container = mock_container()
        tasks.pending_tasks.remove(task)
        tasks.running_tasks.append(task)
        tasks._event_queue = queue.Queue()
        tasks._event_queue.put({
            "Type": "container",
            "Action": "die",
            "Actor": {"Attributes": {
                "name": task.container_name, "exitCode": "0"}},
        })
        tasks.handle_events()
        self.assertEqual(task.state, State.ENDED)
        self.assertEqual(tasks.status, TestStatus.PASS)
        self.assertNotIn(task, tasks.running_tasks)


class TestEventStreamFailures(unittest.TestCase):
    """Without the events stream no task can ever finish: the run loop
    must not start tasks before it is up, and must abort with an error
    when it fails, instead of silently waiting for the timeout (or
    forever, when no timeout is set)."""

    TIMEOUT = 3

    def run_and_capture_exc(self, tasks):
        with patch.object(tasks, "terminate",
                          wraps=tasks.terminate) as terminate:
            start = time.time()
            tasks.run()
            elapsed = time.time() - start
        return terminate.call_args[0][0], elapsed

    def test_events_connect_error_aborts_run(self):
        tasks, ctrl = make_tasks_list([
            {"name": "t1", "image": "busybox"},
        ], timeout=self.TIMEOUT)
        ctrl.docker.events.side_effect = RuntimeError("cannot connect")
        exc, elapsed = self.run_and_capture_exc(tasks)
        self.assertIsNotNone(exc, "a failed events stream must abort the run")
        self.assertLess(elapsed, self.TIMEOUT)
        self.assertEqual(tasks.status, TestStatus.FAIL)
        self.assertFalse(ctrl.docker.containers.create.called,
                         "no task must start without an events stream")

    def test_events_stream_ending_aborts_run(self):
        tasks, ctrl = make_tasks_list([
            {"name": "t1", "image": "busybox"},
        ], timeout=self.TIMEOUT)
        stream = ctrl.docker.events.return_value
        container = ctrl.docker.containers.create.return_value

        def create(**kwargs):
            # the daemon drops the stream once the task is running
            stream.end()
            return container
        ctrl.docker.containers.create.side_effect = create

        exc, elapsed = self.run_and_capture_exc(tasks)
        self.assertIsNotNone(exc, "a dropped events stream must abort the run")
        self.assertLess(elapsed, self.TIMEOUT)
        self.assertNotEqual(tasks.status, TestStatus.PASS)

    def test_no_task_starts_before_stream_is_up(self):
        tasks, ctrl = make_tasks_list([
            {"name": "t1", "image": "busybox"},
        ], timeout=0.5)
        stream = ctrl.docker.events.return_value
        container = ctrl.docker.containers.create.return_value
        order = []

        def slow_events(**kwargs):
            time.sleep(0.2)
            order.append("events")
            return stream

        def create(**kwargs):
            order.append("create")
            return container
        ctrl.docker.events.side_effect = slow_events
        ctrl.docker.containers.create.side_effect = create

        tasks.run()
        self.assertEqual(order, ["events", "create"],
                         "a task started before the events stream is up "
                         "can die unnoticed")


class TestRunLoopThrottle(unittest.TestCase):

    def test_run_loop_sleeps_between_iterations(self):
        tasks, _ = make_tasks_list([
            {"name": "t1", "image": "busybox"},
        ], timeout=0.3)
        with patch("time.sleep") as mock_sleep:
            tasks.run()
        self.assertTrue(mock_sleep.called,
                        "the run loop must throttle itself between "
                        "iterations instead of spinning")


class TestTimeoutExcludesContainerStartup(unittest.TestCase):
    """The scenario timeout must bound the test, not the docker daemon.

    containers.create() materialises the image's writable layer: on a cold
    daemon that takes seconds (5-6s on GitHub runners), against the ~0.2s it
    takes once warm. Charged to the scenario, it made the first test of every
    run fail its own timeout while every later test of the same set passed.
    """

    STARTUP = 0.6
    WAIT = 0.2
    TIMEOUT = 0.4

    def _slow_first_container(self, ctrl):
        container = ctrl.docker.containers.create.return_value
        created = []

        def create(**kwargs):
            if not created:
                time.sleep(self.STARTUP)
            created.append(kwargs.get("name"))
            return container
        ctrl.docker.containers.create.side_effect = create
        return created

    def test_first_container_startup_is_not_charged(self):
        tasks, ctrl = make_tasks_list([
            {"name": "t1", "image": "busybox"},
            {"name": "t2", "image": "busybox",
             "require": [{"started": {"task": "t1", "wait": self.WAIT}}]},
        ], timeout=self.TIMEOUT)
        created = self._slow_first_container(ctrl)

        tasks.run()

        self.assertEqual(len(created), 2,
                         "the second task must still be scheduled: the first "
                         "container's start-up is not test time and must not "
                         "consume the scenario timeout")

    def test_budget_starts_at_the_first_container(self):
        tasks, ctrl = make_tasks_list([
            {"name": "t1", "image": "busybox"},
        ], timeout=self.TIMEOUT)
        self._slow_first_container(ctrl)

        before = time.time()
        tasks.run()

        self.assertGreaterEqual(
            tasks.start_time - before, self.STARTUP * 0.9,
            "the scenario clock must be anchored at the first container, so "
            "that the reported duration measures the test and not the daemon")


class TestTerminateHardening(unittest.TestCase):

    def test_terminate_continues_after_stop_error(self):
        tasks, _ = make_tasks_list([
            {"name": "d1", "image": "busybox", "daemon": True},
            {"name": "d2", "image": "busybox", "daemon": True},
        ])
        d1 = tasks.get_task("d1")
        self.assertIsNotNone(d1)
        d1.container = mock_container()
        d1.container.stop.side_effect = RuntimeError("docker stop failed")
        tasks.pending_tasks.remove(d1)
        tasks.daemon_tasks.append(d1)
        d2 = tasks.get_task("d2")
        self.assertIsNotNone(d2)
        d2.container = mock_container()
        tasks.pending_tasks.remove(d2)
        tasks.daemon_tasks.append(d2)

        tasks.terminate(None)

        self.assertEqual(d2.state, State.ENDED,
                         "one failing stop must not skip the remaining "
                         "tasks: their logs and status would be lost")
        self.assertEqual(tasks.status, TestStatus.FAIL)
        # keep interpreter shutdown quiet: __del__ stops the container
        d1.container.stop.side_effect = None


class TestRequireChainScheduling(unittest.TestCase):
    """Regression: a long require.started chain must fully schedule."""

    CHAIN_LEN = 12

    def _chain_defs(self):
        defs = [{"name": "d0", "image": "busybox", "daemon": True}]
        prev = "d0"
        for i in range(1, self.CHAIN_LEN + 1):
            defs.append({
                "name": f"t{i}",
                "image": "busybox",
                "require": [{"started": {"task": prev, "wait": 0.05}}],
            })
            prev = f"t{i}"
        return defs

    def test_all_tasks_of_require_chain_get_scheduled(self):
        granularity = tasks_list_module.TIMEOUT_GRANULARITY
        tasks_list_module.TIMEOUT_GRANULARITY = 0.02
        try:
            tasks, ctrl = make_tasks_list(self._chain_defs(), timeout=2)
            tasks.run()
        finally:
            tasks_list_module.TIMEOUT_GRANULARITY = granularity

        started = [t for t in tasks if t.start_time]
        self.assertEqual(len(tasks.pending_tasks), 0,
                         "all chained tasks must be scheduled")
        self.assertEqual(len(started), self.CHAIN_LEN + 1)


if __name__ == "__main__":
    unittest.main()
