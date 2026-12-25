import argparse
import json
import re
import subprocess
import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import plugins

COMPONENTS = "homeassistant/components"


@dataclass(frozen=True)
class Issue:
    title: str
    body: str


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Opens an issue for each port that Home Assistant has moved away from."
    )
    parser.add_argument("core", type=Path, help="a clone of Home Assistant Core with the branch dev")
    core: Path = parser.parse_args().core
    for plugin in plugins.plugins(plugins.ROOT):
        issue = compare(plugins.ROOT, plugin, core)
        print(f"{plugin}: {'is current' if issue is None else publish(issue, gh)}")


def compare(root: Path, plugin: str, core: Path) -> Issue | None:
    directory = root / "plugins" / plugin
    port = json.loads((directory / "port.json").read_bytes())
    integration, library = port["integration"], port["library"]
    path = f"{COMPONENTS}/{integration}"
    commits = git(core, "log", "--format=%h %cs %s", f"{port['commit']}..dev", "--", path)
    if not commits:
        return None
    ours = pinned(
        library, tomllib.loads((directory / "pyproject.toml").read_text(encoding="utf-8"))["project"]["dependencies"]
    )
    theirs = pinned(library, requirements(core, f"{path}/manifest.json"))
    pin = (
        f"`{library}` is still at {ours}."
        if ours == theirs
        else f"`{library}` moved from {ours} to {theirs or 'no version: the integration does not name it any more'}."
    )
    body = (
        f"{pin}\n\nThe [integration `{integration}`](https://github.com/home-assistant/core/commits/dev/{path}) "
        f"changed since `{port['commit'][:10]}`, the commit in `port.json`:\n\n```text\n{commits}\n```\n"
    )
    return Issue(f"{plugin}: Home Assistant changed its integration", body)


def requirements(core: Path, manifest: str) -> list[str]:
    if not git(core, "ls-tree", "--name-only", "dev", "--", manifest):
        return []
    return json.loads(git(core, "show", f"dev:{manifest}")).get("requirements", [])


def pinned(library: str, needed: list[str]) -> str | None:
    for requirement in needed:
        name, _, version = requirement.partition("==")
        if normalized(name.partition("[")[0]) == normalized(library):
            return version
    return None


def normalized(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def publish(issue: Issue, gh: Callable[..., str]) -> str:
    listed = gh("issue", "list", "--app", "github-actions", "--limit", "1000", "--json", "title,url,body")
    known = next((known for known in json.loads(listed) if known["title"] == issue.title), None)
    if known is None:
        return "opened " + gh("issue", "create", "--title", issue.title, "--body", issue.body)
    if known["body"].strip() == issue.body.strip():
        return "nothing new for " + known["url"]
    return "updated " + gh("issue", "edit", known["url"], "--body", issue.body)


def git(repository: Path, *arguments: str) -> str:
    return run("git", "-C", str(repository), *arguments)


def gh(*arguments: str) -> str:
    return run("gh", *arguments)


def run(*command: str) -> str:
    return subprocess.run(command, stdout=subprocess.PIPE, text=True, encoding="utf-8", check=True).stdout.strip()


if __name__ == "__main__":
    main()
