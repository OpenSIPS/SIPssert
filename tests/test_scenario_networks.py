#!/usr/bin/env python
"""Unit tests for the scenario network lists (sipssert.scenario.Scenario).

Regression test: Scenario.__init__() appended the scenario's `network` to
its `networks` list in place. That list is often the test set's default
list, shared by every scenario, and it is also handed to the tasks as
their default `networks`. As a result the test set defaults grew with
every scenario, and tasks inheriting both `network` and `networks` got
the same network twice.
"""

import os
import shutil
import tempfile
import unittest
from unittest.mock import MagicMock

from sipssert import logger
from sipssert.scenario import Scenario

TMP_DIR = tempfile.mkdtemp(prefix="sipssert_test_")


def setUpModule():
    logger.init_logger({"file": os.path.join(TMP_DIR, "test.log"),
                        "level": "CRITICAL"}, None)


def tearDownModule():
    shutil.rmtree(TMP_DIR, ignore_errors=True)


def make_test_set(default_network=None, default_networks=None):
    test_set = MagicMock()
    test_set.name = "set"
    test_set.config.get_defines.return_value = {}
    test_set.config.get.side_effect = lambda key, default=None: default
    test_set.default_network = default_network
    test_set.default_networks = default_networks
    test_set.task_templates = {}
    test_set.tracing = {}
    return test_set


def make_controller():
    ctrl = MagicMock()
    ctrl.no_trace = False
    return ctrl


def make_scenario(test_set, name, yml):
    scen_dir = os.path.join(TMP_DIR, "scenarios", name)
    os.makedirs(scen_dir, exist_ok=True)
    with open(os.path.join(scen_dir, "scenario.yml"), "w") as f:
        f.write(yml)
    logs_dir = os.path.join(TMP_DIR, "logs")
    os.makedirs(logs_dir, exist_ok=True)
    return Scenario(os.path.join(scen_dir, "scenario.yml"),
                    make_controller(), test_set, logs_dir, {})


TASK_ONLY = """
tasks:
  - name: t1
    image: busybox
"""

NETWORK_AND_TASK = """
network: net_b
tasks:
  - name: t1
    image: busybox
"""


class TestScenarioNetworks(unittest.TestCase):

    def test_test_set_defaults_not_modified(self):
        test_set = make_test_set(default_networks=["net_a"])
        make_scenario(test_set, "s1", NETWORK_AND_TASK)
        make_scenario(test_set, "s2", NETWORK_AND_TASK)
        self.assertEqual(test_set.default_networks, ["net_a"])

    def test_tracer_sees_network_and_networks(self):
        test_set = make_test_set(default_networks=["net_a"])
        scen = make_scenario(test_set, "s3", NETWORK_AND_TASK)
        # two networks: the tracer captures on "any"
        self.assertEqual(scen.tracer.interface, "any")

    def test_task_gets_each_network_once(self):
        test_set = make_test_set(default_networks=["net_a"])
        scen = make_scenario(test_set, "s4", NETWORK_AND_TASK)
        names = [net[0] for net in scen.tasks.get_task("t1").networks]
        self.assertEqual(sorted(names), ["net_a", "net_b"])

    def test_inherited_network_and_networks(self):
        test_set = make_test_set(default_network="net_b",
                                 default_networks=["net_a"])
        for name in ("s5", "s6"):
            scen = make_scenario(test_set, name, TASK_ONLY)
            names = [net[0] for net in scen.tasks.get_task("t1").networks]
            self.assertEqual(sorted(names), ["net_a", "net_b"])
        self.assertEqual(test_set.default_networks, ["net_a"])

    def test_single_string_networks(self):
        scen = make_scenario(make_test_set(), "s7",
                             "networks: net_a\n" + TASK_ONLY)
        self.assertEqual(scen.tracer.interface, "net_a")


if __name__ == "__main__":
    unittest.main()
