#!/usr/bin/env python
"""Unit tests for the task dependencies (sipssert.dependencies)."""

import os
import shutil
import tempfile
import unittest

from sipssert import logger
from sipssert.dependencies import (parse_dependencies, TaskDepAfter,
                                   TaskDepStopped)
from sipssert.state import State


LOG_DIR = tempfile.mkdtemp(prefix="sipssert_test_")


def setUpModule():
    logger.init_logger({"file": os.path.join(LOG_DIR, "test.log"),
                        "level": "CRITICAL"}, None)


def tearDownModule():
    shutil.rmtree(LOG_DIR, ignore_errors=True)


class FakeTask:
    """The parts of a task the dependencies look at"""

    def __init__(self, name, daemon):
        self.name = name
        self.daemon = daemon
        self.state = State.PENDING
        self.start_time = None
        self.end_time = None

    def start(self, now):
        self.state = State.ACTIVE
        self.start_time = now

    def stop(self, now):
        self.state = State.ENDED
        self.end_time = now


class FakeTaskList:
    def __init__(self, *tasks):
        self.tasks = {t.name: t for t in tasks}

    def get_task(self, name):
        return self.tasks.get(name)


class TestStoppedDependency(unittest.TestCase):

    def setUp(self):
        self.server = FakeTask("OpenSIPS", daemon=True)
        self.tasks = FakeTaskList(self.server)

    def test_parse(self):
        deps = parse_dependencies({"stopped": {"task": "OpenSIPS", "wait": 1}})
        self.assertEqual(len(deps), 1)
        self.assertIsInstance(deps[0], TaskDepStopped)
        self.assertEqual(deps[0].task_name, "OpenSIPS")
        self.assertEqual(deps[0].wait, 1.0)
        deps = parse_dependencies({"Stopped": "OpenSIPS"})
        self.assertIsInstance(deps[0], TaskDepStopped)

    def test_daemon_must_stop(self):
        dep = parse_dependencies({"stopped": "OpenSIPS"})[0]
        self.assertFalse(dep.satisfied(None, self.tasks, 10))
        self.server.start(10)
        # 'after' a daemon is met once it runs; 'stopped' is not
        self.assertTrue(TaskDepAfter("OpenSIPS").satisfied(None, self.tasks, 11))
        self.assertFalse(dep.satisfied(None, self.tasks, 11))
        self.server.stop(12)
        self.assertTrue(dep.satisfied(None, self.tasks, 12))

    def test_wait_counts_from_the_stop(self):
        dep = parse_dependencies({"stopped": {"task": "OpenSIPS", "wait": 2}})[0]
        self.server.start(10)
        self.server.stop(20)
        self.assertFalse(dep.satisfied(None, self.tasks, 21))
        self.assertTrue(dep.satisfied(None, self.tasks, 22))

    def test_non_daemon(self):
        client = FakeTask("Client", daemon=False)
        tasks = FakeTaskList(client)
        dep = parse_dependencies({"stopped": "Client"})[0]
        client.start(1)
        self.assertFalse(dep.satisfied(None, tasks, 2))
        client.stop(3)
        self.assertTrue(dep.satisfied(None, tasks, 3))

    def test_unknown_task(self):
        dep = parse_dependencies({"stopped": "Nobody"})[0]
        self.assertFalse(dep.satisfied(None, self.tasks, 1))


if __name__ == "__main__":
    unittest.main()
