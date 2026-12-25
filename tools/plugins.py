import argparse
import json
import re
import subprocess
from collections.abc import Iterable
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OFFERED_PYTHONS = ("3.12", "3.13", "3.14", "3.15")
ABOUT_NO_BUILD = {".gitignore", "LICENSE", "NOTICE", "renovate.json"}


def main() -> None:
    arguments = parse()
    match arguments.command:
        case "changed":
            print(json.dumps(changed(ROOT, arguments.base)))
        case "pythons":
            print(*pythons(ROOT, arguments.plugin))
        case _:
            plugin, version = release(ROOT, arguments.tag)
            arguments.notes.write_text(notes(ROOT, plugin, version), encoding="utf-8")
            print(f"plugin={plugin}\nversion={version}")


def parse() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Answers what the workflows ask about the plugins.")
    commands = parser.add_subparsers(dest="command", required=True)
    changed_command = commands.add_parser("changed", help="the plugins to check, as a JSON list")
    changed_command.add_argument("--base", default="", help="the commit to compare with; without one, every plugin")
    pythons_command = commands.add_parser("pythons", help="the versions of Python a plugin is tested on")
    pythons_command.add_argument("plugin")
    release_command = commands.add_parser("release", help="the plugin and the version of a release tag")
    release_command.add_argument("tag")
    release_command.add_argument("--notes", type=Path, required=True, help="the file for the section of the changelog")
    return parser.parse_args()


def plugins(root: Path) -> list[str]:
    return sorted(manifest.parent.name for manifest in root.glob("plugins/*/reeve-plugin.json"))


def changed(root: Path, base: str) -> list[str]:
    if not base:
        return plugins(root)
    difference = subprocess.run(
        ["git", "diff", "--name-only", "--no-renames", "-z", base, "HEAD"],
        cwd=root,
        stdout=subprocess.PIPE,
        text=True,
        check=True,
    )
    return touched(plugins(root), difference.stdout.split("\0")[:-1])


def touched(known: list[str], files: Iterable[str]) -> list[str]:
    found: set[str] = set()
    for file in files:
        match file.split("/"):
            case ["plugins", plugin, _, *_]:
                found.add(plugin)
            case [name] if name in ABOUT_NO_BUILD or name.endswith(".md"):
                pass
            case _:
                return known
    return [plugin for plugin in known if plugin in found]


def pythons(root: Path, plugin: str) -> list[str]:
    needed = json.loads((root / "plugins" / plugin / "reeve-plugin.json").read_bytes())["python"]
    if "versions" in needed:
        return needed["versions"]
    if needed["minimum"] not in OFFERED_PYTHONS:
        raise SystemExit(f"{plugin} needs Python {needed['minimum']}, which is not in OFFERED_PYTHONS of {__file__}")
    return [*OFFERED_PYTHONS[OFFERED_PYTHONS.index(needed["minimum"]) :]]


def release(root: Path, tag: str) -> tuple[str, str]:
    parts = re.fullmatch(r"([^/]+)/v(\d+\.\d+\.\d+)", tag)
    if parts is None or parts[1] not in plugins(root):
        raise SystemExit(f"The tag {tag} is not <plugin>/vX.Y.Z with a plugin of {', '.join(plugins(root))}")
    return parts[1], parts[2]


def notes(root: Path, plugin: str, version: str) -> str:
    changelog = (root / "CHANGELOG.md").read_text(encoding="utf-8")
    for section in re.split(r"^## ", changelog, flags=re.MULTILINE)[1:]:
        heading, _, text = section.partition("\n")
        if heading.startswith(f"{plugin} {version} - ") and text.strip():
            return text.strip() + "\n"
    raise SystemExit(f"CHANGELOG.md has no section '## {plugin} {version} - YYYY-MM-DD' with text")


if __name__ == "__main__":
    main()
