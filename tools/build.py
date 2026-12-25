import argparse
import hashlib
import io
import json
import shutil
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PLUGIN_FILES = ("*.py", "reeve-python.json")
PLATFORMS = ("linux-x64", "linux-arm64")


def main():
    arguments = parse()
    plugin = ROOT / "plugins" / arguments.plugin
    wheels = [download(package) for package in json.loads((plugin / "packages.lock.json").read_text())]
    launchers = [(platform, arguments.launcher / platform / "python-plugin") for platform in PLATFORMS]
    built = [(platform, launcher) for platform, launcher in launchers if launcher.exists()]
    if not built:
        raise SystemExit(f"{arguments.launcher} has no launcher for {' or '.join(PLATFORMS)}")
    for platform, launcher in built:
        out = arguments.out / arguments.plugin / platform
        if out.exists():
            raise SystemExit(f"{out} exists already; delete it or choose another --out")
        packages = out / "packages"
        packages.mkdir(parents=True)
        for pattern in PLUGIN_FILES:
            for file in plugin.glob(pattern):
                shutil.copy(file, out)
        shutil.copy(launcher, out)
        shutil.copytree(arguments.sdk / "languages" / "python" / "reeve", packages / "reeve", ignore=shutil.ignore_patterns("__pycache__"))
        for wheel in wheels:
            with zipfile.ZipFile(io.BytesIO(wheel)) as archive:
                archive.extractall(packages)
        print(f"BUILT: {out}")


def parse():
    parser = argparse.ArgumentParser(description="Builds a plugin directory for every platform with a launcher.")
    parser.add_argument("plugin")
    parser.add_argument("--sdk", type=Path, required=True, help="a checkout of reeve-sdk")
    parser.add_argument("--launcher", type=Path, required=True, help="the output directory of languages/python/build-launcher.sh")
    parser.add_argument("--out", type=Path, required=True)
    return parser.parse_args()


def download(package):
    with urllib.request.urlopen(package["url"], timeout=60) as response:
        content = response.read()
    found = hashlib.sha256(content).hexdigest()
    if found != package["sha256"]:
        raise SystemExit(f"{package['name']} has the SHA-256 {found} instead of {package['sha256']}")
    return content


if __name__ == "__main__":
    main()
