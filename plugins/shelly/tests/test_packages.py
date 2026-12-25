import json
import subprocess
import sys
import tomllib
import unittest
from pathlib import Path

PROJECT = Path(__file__).parent.parent
LEFT_OUT = {"pyric", "bluetooth-auto-recovery", "habluetooth", "bluetooth-data-tools", "cryptography", "zeroconf"}
"""What the library needs for Bluetooth scanners and mDNS only. PyRIC is under the GPL and must not be shipped."""

LOADED = """
import json, sys
from importlib.metadata import packages_distributions
import main
distributions = packages_distributions()
print(json.dumps(sorted({name for module in sys.modules for name in distributions.get(module.partition(".")[0], [])})))
"""


class PackageTests(unittest.TestCase):
    def setUp(self) -> None:
        lock = tomllib.loads((PROJECT / "uv.lock").read_text(encoding="utf-8"))
        self.locked = {package["name"]: package for package in lock["package"]}

    def test_the_packages_that_must_not_be_shipped_are_not_in_the_lock(self) -> None:
        self.assertEqual(LEFT_OUT & self.locked.keys(), set())

    def test_the_plugin_runs_with_the_packages_that_are_shipped(self) -> None:
        shipped: set[str] = set()
        waiting = ["shelly"]
        while waiting:
            name = waiting.pop()
            if name in self.locked and name not in shipped:
                shipped.add(name)
                waiting += [needed["name"] for needed in self.locked[name].get("dependencies", [])]

        run = subprocess.run(
            [sys.executable, "-W", "error", "-c", LOADED], cwd=PROJECT, capture_output=True, text=True, check=False
        )

        self.assertEqual(run.stderr, "")
        loaded = {name.lower().replace("_", "-").replace(".", "-") for name in json.loads(run.stdout)}
        self.assertIn("aioshelly", loaded)
        self.assertLessEqual(loaded, shipped)
