"""Leaves a directory of a package out of the builds of a plugin.

`pyproject.toml` of the plugin names it, with the version of the package and every file in it:

    [tool.leave-out.some-package]
    version = "1.2.3"
    directory = "some_package/part"
    files = ["__init__.py", "code.py"]
    marks = ["_name_in_the_code"]

Another version or another file fails the build, so that somebody looks before an update brings the code back. The marks
are names from the code, which no file of the package may have.

A plugin that repeats code of a file which is kept names the file and its SHA-256 under
`[tool.leave-out.some-package.repeated]`, and another content of it fails the build too.
"""

import argparse
import hashlib
import io
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import zipfile
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from plugins import ROOT, pythons

PLATFORMS = ("linux-x64", "linux-arm64")
GZIP = b"\x1f\x8b"
"""What a file begins with that is compressed with gzip."""
ARCHIVES = (".7z", ".bz2", ".egg", ".gz", ".pyz", ".tar", ".tgz", ".whl", ".xz", ".zip", ".zst")
UNCHANGED = "Nothing else is changed."
OWN = """
import os, sys, main
build = os.getcwd()
shipped = {name.partition(".")[0] for name in os.listdir() + os.listdir("packages")}
files = {name: getattr(sys.modules.get(name), "__file__", None) for name in shipped}
foreign = [name for name, file in files.items() if file and not file.startswith(build)]
sys.exit(f"Not loaded from the build: {foreign}" if foreign else 0)
"""
CHANGED = "Nothing else is changed, except for the packages whose entry says so."


class LeaveOutError(Exception):
    pass


@dataclass(frozen=True)
class LeftOut:
    package: str
    version: str
    directory: PurePosixPath
    files: frozenset[str]
    marks: tuple[str, ...]
    repeated: dict[str, str]
    """The SHA-256 of files that are kept, by their path. The plugin has code of its own in place of a part of them."""

    @property
    def names(self) -> frozenset[str]:
        """The names of the modules, which are looked for everywhere and in any form."""
        return frozenset(PurePosixPath(file).name.partition(".")[0] for file in self.files) - {"__init__"}


def main() -> None:
    parser = argparse.ArgumentParser(description="Leaves a directory of a package out of the builds of a plugin.")
    parser.add_argument("command", choices=["remove", "check", "run"])
    parser.add_argument("plugin")
    parser.add_argument("path", type=Path, help="the directory of the builds for remove, layer.tar for check and run")
    arguments = parser.parse_args()
    project = ROOT / "plugins" / arguments.plugin
    left_out = read(project)
    try:
        match arguments.command:
            case "remove":
                remove(arguments.path, left_out)
            case "check":
                check(arguments.path, left_out)
            case _ if left_out:
                run(arguments.path, project, pythons(ROOT, arguments.plugin))
            case _:
                pass
    except LeaveOutError as error:
        sys.exit(f"{arguments.plugin}: {error}")


def read(project: Path) -> list[LeftOut]:
    tables: dict[str, dict[str, Any]] = (
        tomllib.loads((project / "pyproject.toml").read_text(encoding="utf-8")).get("tool", {}).get("leave-out", {})
    )
    return [
        LeftOut(
            package,
            table["version"],
            PurePosixPath(table["directory"]),
            frozenset(table["files"]),
            tuple(table["marks"]),
            table.get("repeated", {}),
        )
        for package, table in tables.items()
    ]


def remove(builds: Path, left_out: Iterable[LeftOut]) -> None:
    for entry in left_out:
        for platform in PLATFORMS:
            _remove(builds / platform, entry)


def _remove(build: Path, entry: LeftOut) -> None:
    name = entry.package.replace("-", "_")
    copies = {
        copy: copy.name.removeprefix(f"{name}-").removesuffix(".dist-info")
        for copy in sorted(build.glob(f"packages*/{name}-*.dist-info"))
    }
    if entry.version not in copies.values():
        raise LeaveOutError(f"{build} has no {entry.package} {entry.version}. Look at the new version first.")
    for copy, version in copies.items():
        if version != entry.version:
            raise LeaveOutError(f"{copy.parent} has {entry.package} {version} beside {entry.version}.")
    for copy in copies:
        found = copy / "RECORD"
        for path, digest in entry.repeated.items():
            file = copy.parent / path
            if not file.is_file() or hashlib.sha256(file.read_bytes()).hexdigest() != digest:
                raise LeaveOutError(f"{file} is not the one that the plugin was written for. Compare the two first.")
        directory = found.parents[1] / entry.directory
        files: set[str] = {file.relative_to(directory).as_posix() for file in directory.rglob("*") if file.is_file()}
        if files.symmetric_difference(entry.files):
            difference = ", ".join(sorted(files ^ entry.files))
            raise LeaveOutError(f"{directory} does not have the files that are left out: {difference}")
        lines = found.read_text(encoding="utf-8").splitlines(keepends=True)
        found.write_text(
            "".join(line for line in lines if not line.startswith(f"{entry.directory}/")), encoding="utf-8"
        )
        shutil.rmtree(directory)
    notices = build / "THIRD-PARTY-NOTICES.txt"
    text = notices.read_text(encoding="utf-8")
    if CHANGED not in text:
        if text.count(UNCHANGED) != 1:
            raise LeaveOutError(f"{notices} does not say '{UNCHANGED}' any more.")
        notices.write_text(text.replace(UNCHANGED, CHANGED), encoding="utf-8")


def check(layer: Path, left_out: Iterable[LeftOut]) -> None:
    """Looks into the package itself, for both platforms."""
    entries = list(left_out)
    if not entries:
        return
    marks = [mark for entry in entries for mark in entry.marks]
    with tarfile.open(layer) as tar:
        names = [PurePosixPath(name) for name in tar.getnames()]
        for member in tar:
            if (file := tar.extractfile(member)) is None:
                continue
            content = file.read()
            is_archive = content.startswith(GZIP) or zipfile.is_zipfile(io.BytesIO(content))
            if member.name.endswith(ARCHIVES) or is_archive:
                raise LeaveOutError(f"{layer}: {member.name} is an archive, into which nobody looks.")
            for mark in marks:
                if mark.encode() in content:
                    raise LeaveOutError(f"{layer}: {member.name} has {mark}, which is to be left out.")
    for entry in entries:
        package = entry.directory.parts[0]
        for platform in PLATFORMS:
            files = [name for name in names if name.parts[0] == platform]
            if not any(name.parts[2:] == (package, "__init__.py") for name in files):
                raise LeaveOutError(f"{layer} has no {package} for {platform}.")
            for name in files:
                is_inside = PurePosixPath(*name.parts[2:]).is_relative_to(entry.directory)
                if is_inside or name.name.partition(".")[0] in entry.names:
                    raise LeaveOutError(f"{layer} has {name}, which is to be left out.")


def run(layer: Path, project: Path, versions: Iterable[str]) -> None:
    """Runs the tests of the plugin with the plugin and the packages of the build for this platform."""
    with tempfile.TemporaryDirectory() as directory, tarfile.open(layer) as tar:
        tar.extractall(directory, filter="data")
        build = Path(directory) / PLATFORMS[0]
        shutil.copytree(project / "tests", build / "tests", ignore=shutil.ignore_patterns("__pycache__"))
        for name in ("conftest.py", "pyproject.toml", "uv.lock", "reeve-plugin.json"):
            shutil.copy(project / name, build)
        for version in versions:
            packages = [build / "packages", build / f"packages-cp{version.replace('.', '')}"]
            environment = os.environ | {"PYTHONPATH": os.pathsep.join(str(path) for path in packages)}
            uv = ["uv", "run", "--project", str(project), "--locked", "--isolated", "--python", version]
            for command in (["-c", OWN], ["-m", "pytest", "-p", "no:cacheprovider"]):
                if subprocess.run([*uv, "python", *command], cwd=build, env=environment, check=False).returncode == 0:
                    continue
                raise LeaveOutError(f"The tests fail with the packages of {layer} on Python {version}.")


if __name__ == "__main__":
    main()
