import json
import subprocess
from pathlib import Path

import pytest

import plugins


@pytest.fixture
def root(tmp_path: Path) -> Path:
    for plugin, python in {"lamp": {"minimum": "3.14"}, "meter": {"versions": ["3.13", "3.15"]}}.items():
        directory = tmp_path / "plugins" / plugin
        directory.mkdir(parents=True)
        (directory / "reeve-plugin.json").write_text(json.dumps({"python": python}))
    (tmp_path / "CHANGELOG.md").write_text(
        "# Changelog\n\n## meter Unreleased\n\n- Faster.\n\n## lamp 1.0.10 - 2026-02-01\n\n- Ten.\n\n"
        "## lamp 1.0.1 - 2026-01-01\n\n### Fixed\n\n- One.\n\n## lamp 1.0.0 - 2025-12-31\n"
    )
    return tmp_path


def git(root: Path, *arguments: str) -> None:
    identity = ["-c", "user.name=test", "-c", "user.email=test@example.org", "-c", "commit.gpgsign=false"]
    subprocess.run(["git", *identity, *arguments], cwd=root, check=True, stdout=subprocess.DEVNULL)


def test_a_change_to_one_plugin_checks_that_plugin_only(root: Path) -> None:
    git(root, "init", "--quiet")
    git(root, "add", ".")
    git(root, "commit", "--quiet", "--message", "one")
    (root / "plugins" / "lamp" / "a file with ü.py").touch()
    git(root, "add", ".")
    git(root, "commit", "--quiet", "--message", "two")

    assert plugins.changed(root, "HEAD^1") == ["lamp"]
    assert plugins.changed(root, "HEAD") == []
    assert plugins.changed(root, "") == ["lamp", "meter"]


@pytest.mark.parametrize(
    ("files", "expected"),
    [
        (["plugins/meter/tests/simulator.py", "README.md", "CHANGELOG.md"], ["meter"]),
        (["plugins/deleted/main.py", "NOTICE", "renovate.json"], []),
        (["plugins/lamp/main.py", "ruff.toml"], ["lamp", "meter"]),
        ([".github/workflows/ci.yml"], ["lamp", "meter"]),
        (["tools/sdk-packages.sh"], ["lamp", "meter"]),
        (["notices/some-package.txt"], ["lamp", "meter"]),
    ],
)
def test_what_all_plugins_share_checks_all_of_them(files: list[str], expected: list[str]) -> None:
    assert plugins.touched(["lamp", "meter"], files) == expected


def test_a_plugin_is_tested_on_the_versions_it_accepts(root: Path) -> None:
    assert plugins.pythons(root, "lamp") == ["3.14", "3.15"]
    assert plugins.pythons(root, "meter") == ["3.13", "3.15"]


def test_a_tag_releases_one_plugin_with_its_section_of_the_changelog(root: Path) -> None:
    assert plugins.release(root, "lamp/v1.0.1") == ("lamp", "1.0.1")
    assert plugins.notes(root, "lamp", "1.0.1") == "### Fixed\n\n- One.\n"


@pytest.mark.parametrize("tag", ["v1.0.0", "lamp/1.0.0", "lamp/v1.0", "lamp/v1.0.0-rc.1", "unknown/v1.0.0"])
def test_another_tag_is_refused(root: Path, tag: str) -> None:
    with pytest.raises(SystemExit, match="The tag"):
        plugins.release(root, tag)


@pytest.mark.parametrize("version", ["1.0.0", "2.0.0"])
def test_a_release_without_notes_is_refused(root: Path, version: str) -> None:
    with pytest.raises(SystemExit, match="has no section"):
        plugins.notes(root, "lamp", version)
