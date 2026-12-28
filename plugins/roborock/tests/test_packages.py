import json
import subprocess
import sys
import tomllib
import unittest
from pathlib import Path

PROJECT = Path(__file__).parent.parent

LOADED = """
import json, sys
from importlib.metadata import packages_distributions
sys.modules["cffi"] = None
import main, PIL
distributions = packages_distributions()
packages = {module.partition(".")[0] for module, loaded in sys.modules.items() if loaded}
names = {name for package in packages for name in distributions.get(package, [])}
loaded = [module for name, module in sys.modules.items() if name.startswith("roborock.map")]
maps = [module.__file__ for module in loaded if "__file__" in vars(module)]
print(json.dumps([PIL.__file__, sorted(names), maps]))
"""


class PackageTests(unittest.TestCase):
    def test_the_plugin_runs_with_the_packages_that_are_shipped(self) -> None:
        """Pillow is not one of them, as it is too big. A small package of the plugin has its name.

        PyCryptodome uses cffi when it finds it, which is only here, for the certificates of the tests.
        """
        lock = tomllib.loads((PROJECT / "uv.lock").read_text(encoding="utf-8"))
        locked = {package["name"]: package for package in lock["package"]}
        shipped: set[str] = set()
        waiting = ["roborock"]
        while waiting:
            name = waiting.pop()
            if name in locked and name not in shipped:
                shipped.add(name)
                waiting += [needed["name"] for needed in locked[name].get("dependencies", [])]

        run = subprocess.run(
            [sys.executable, "-W", "error", "-c", LOADED], cwd=PROJECT, capture_output=True, text=True, check=False
        )

        self.assertEqual(run.stderr, "")
        pillow, names, maps = json.loads(run.stdout)
        self.assertEqual(Path(pillow).parent, PROJECT / "PIL")
        self.assertEqual(maps, [], "The part of the library that reads maps is not shipped")
        loaded = {name.lower().replace("_", "-").replace(".", "-") for name in names}
        self.assertIn("python-roborock", loaded)
        self.assertNotIn("pillow", locked)
        self.assertLessEqual(loaded, shipped)
