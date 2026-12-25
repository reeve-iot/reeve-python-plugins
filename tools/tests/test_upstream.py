import json
import subprocess
from pathlib import Path

import pytest

import upstream


class Core:
    def __init__(self, directory: Path) -> None:
        self.directory = directory
        directory.mkdir()
        self.git("init", "--quiet", "--initial-branch", "dev")

    def commit(self, subject: str, file: str, text: str) -> str:
        path = self.directory / upstream.COMPONENTS / file
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        self.git("add", ".")
        return self.save(subject)

    def remove(self, subject: str, integration: str) -> None:
        self.git("rm", "-r", "--quiet", f"{upstream.COMPONENTS}/{integration}")
        self.save(subject)

    def save(self, subject: str) -> str:
        identity = ["-c", "user.name=test", "-c", "user.email=test@example.org", "-c", "commit.gpgsign=false"]
        self.git(*identity, "commit", "--quiet", "--message", subject)
        return self.git("rev-parse", "HEAD")

    def git(self, *arguments: str) -> str:
        return upstream.git(self.directory, *arguments)


@pytest.fixture
def core(tmp_path: Path) -> Core:
    return Core(tmp_path / "core")


@pytest.fixture
def root(tmp_path: Path, core: Core) -> Path:
    ported = core.commit("Add lamp", "lamp/manifest.json", manifest("Lamp_API[fast]==1.0"))
    directory = tmp_path / "plugins" / "lamp"
    directory.mkdir(parents=True)
    (directory / "port.json").write_text(json.dumps({"integration": "lamp", "commit": ported, "library": "lamp-api"}))
    (directory / "pyproject.toml").write_text('[project]\ndependencies = ["other==9", "lamp-api==1.0"]\n')
    return tmp_path


def manifest(*requirements: str) -> str:
    return json.dumps({"domain": "lamp", "requirements": requirements})


def test_a_port_is_current_when_only_other_integrations_changed(root: Path, core: Core) -> None:
    core.commit("Bump meter", "meter/manifest.json", manifest("meter==2"))
    core.commit("Add lamp shades", "lamp_shade/light.py", "")

    assert upstream.compare(root, "lamp", core.directory) is None


def test_an_issue_names_the_moved_library_and_the_commits(root: Path, core: Core) -> None:
    core.commit("Fix lamp by @someone (#12)", "lamp/light.py", "fixed")
    core.commit("Bump meter", "meter/manifest.json", manifest("meter==2"))
    core.commit("Bump lamp-api", "lamp/manifest.json", manifest("lamp-api==1.1"))

    issue = upstream.compare(root, "lamp", core.directory)

    assert issue is not None
    assert "moved from 1.0 to 1.1" in issue.body
    commits = issue.body.split("```")[1]
    assert "Bump lamp-api" in commits
    assert "Fix lamp by @someone (#12)" in commits
    assert "Bump meter" not in commits
    assert "Add lamp" not in commits


def test_a_change_without_a_new_library_says_so(root: Path, core: Core) -> None:
    core.commit("Fix lamp", "lamp/light.py", "fixed")

    issue = upstream.compare(root, "lamp", core.directory)

    assert issue is not None
    assert "still at 1.0" in issue.body


def test_an_integration_that_was_removed_is_reported(root: Path, core: Core) -> None:
    core.commit("Keep meter", "meter/manifest.json", manifest("meter==2"))
    core.remove("Remove lamp", "lamp")

    issue = upstream.compare(root, "lamp", core.directory)

    assert issue is not None
    assert "does not name it any more" in issue.body
    assert "Remove lamp" in issue.body


def test_a_commit_that_core_does_not_have_fails(root: Path, core: Core) -> None:
    (root / "plugins" / "lamp" / "port.json").write_text(
        json.dumps({"integration": "lamp", "commit": "0" * 40, "library": "lamp-api"})
    )

    with pytest.raises(subprocess.CalledProcessError):
        upstream.compare(root, "lamp", core.directory)


class GitHub:
    def __init__(self) -> None:
        self.issues: dict[str, dict[str, str]] = {}

    def __call__(self, *arguments: str) -> str:
        options = dict(zip(arguments[2::2], arguments[3::2], strict=False))
        match arguments:
            case ["issue", "list", *_]:
                return json.dumps([{"url": url, **issue} for url, issue in self.issues.items()])
            case ["issue", "create", *_]:
                url = f"https://example.org/{len(self.issues) + 1}"
                self.issues[url] = {"title": options["--title"], "body": options["--body"]}
                return url
            case ["issue", "edit", url, "--body", body]:
                self.issues[url]["body"] = body
                return url
            case _:
                raise AssertionError(arguments)


def test_a_port_has_one_issue_which_later_runs_keep_up_to_date() -> None:
    github = GitHub()

    upstream.publish(upstream.Issue("lamp", "one\n"), github)
    upstream.publish(upstream.Issue("meter", "one\n"), github)
    upstream.publish(upstream.Issue("lamp", "two\n"), github)

    assert [issue["body"] for issue in github.issues.values()] == ["two\n", "one\n"]
