# Contributing

## Prerequisites

- [`uv`](https://docs.astral.sh/uv/) 0.14 or newer. It brings the versions of Python the tests run on.
- To build a package: the .NET 11 SDK.

## Layout

```text
plugins/<plugin>/          one plugin; the directory has the name of its pluginTypeId
  main.py, *.py            the plugin
  reeve-plugin.json        the manifest
  pyproject.toml, uv.lock  the packages it needs
  port.json                what it was ported from
  tests/                   its tests and the simulator of its devices
  README.md                what it does, what is ported and what is not
notices/                   licence texts that packages leave out, one file for each package
tools/                     what the workflows run
ruff.toml                  the rules of ruff for all of them
```

`port.json` has three members: `integration` is the domain of the Home Assistant integration, `commit` the commit of
[Home Assistant Core](https://github.com/home-assistant/core) the port was last compared with, and `library` the package in
`pyproject.toml` that stays at the version Home Assistant pins.

## Checking a plugin

In the directory of the plugin:

```bash
uv run ruff check .
uv run ruff format --check .
uv run pyright
uv run --isolated --python 3.14 pytest
```

The tests run on every Python the plugin accepts. For a plugin with `minimum` these are that version and the later ones in
`OFFERED_PYTHONS` of `tools/plugins.py`, which are the versions a pool offers.

## Building a package

`reeve-python` comes from the package `reeve-plugin-dev` on PyPI and `reeve-plugindev` from nuget.org. In the root of the
repository:

```bash
dotnet tool install Reeve.PluginDev --version 1.16.0 --tool-path build/tools
uvx --from reeve-plugin-dev==1.16.0 reeve-python build --project plugins/blebox --out build/blebox
build/tools/reeve-plugindev pack --manifest plugins/blebox/reeve-plugin.json \
    --build linux-x64=build/blebox/linux-x64 --build linux-arm64=build/blebox/linux-arm64 \
    --out build/blebox-package --unsigned
```

A plugin can leave a directory of a package out of its builds. `[tool.leave-out.<package>]` in its `pyproject.toml`
names it, with the version of the package, every file in it and some names from its code, and the plugin brings what
takes its place. For such a plugin, `roborock` for now, remove the directory between the two steps and look at the
package afterwards:

```bash
uv run --project tools tools/leave_out.py remove roborock build/roborock
uv run --project tools tools/leave_out.py check roborock build/roborock-package/layer.tar
uv run --project tools tools/leave_out.py run roborock build/roborock-package/layer.tar
```

`remove` fails when the package has another version or other files, so look at the new version before you change the
table. The same goes for a file under `repeated`, of which the plugin has a part in its own code. It changes the build
in place: after a failure, or to run it again, build again first. `check` looks for the files and the names from the
code in the package for both platforms and allows no archive in it, and `run` runs the tests of the plugin with the code
and the packages in it. Say in `notices/<package>.txt` and in [NOTICE](NOTICE) what was left out and why.

To move to another release of the SDK, change `SDK_VERSION` in both `ci.yml` and `release.yml`, the version of
`reeve-plugin` in `pyproject.toml` and `minSdkVersion` in `reeve-plugin.json` of each plugin, the versions in the commands
above and the version of Reeve in [README.md](README.md), and run `uv lock` in the directory of each plugin.

## What CI checks

`.github/workflows/ci.yml` checks the plugins a change touches: `ruff`, `pyright`, the tests on every Python, the build for
both platforms, the package. A change to anything the plugins share, such as `ruff.toml`, `notices/`, `tools/` or a
workflow, checks all of them, and so does a run started by hand. The Markdown files in the root, `LICENSE`, `NOTICE`,
`renovate.json` and `.gitignore` check none.

SonarCloud analyses the code and its test coverage when the repository has the secret `SONAR_TOKEN`. Without it the job is
green too, and a notice in the run says that nothing was analysed. The project is described in `sonar-project.properties`.

CodeRabbit reviews a pull request once, when it is opened. Comment `@coderabbitai review` to review the commits since
then. Its settings live in `.coderabbit.yaml`.

## Porting an integration

A port is written anew on the device library of the integration. It contains no copy of Home Assistant's own classes.

1. **Pin the library** in `pyproject.toml` at the version in the integration's `manifest.json`, run `uv lock` and read
   every licence in the lock, see [licences](#licences).
2. **Decide the devices.** One Reeve device is one thing a person names: a lamp, a plug, a shutter, a thermostat. A device
   of Home Assistant is the candidate, and its entities become members of it: a light entity a Light, the relays of one
   box the channels of a Switch, the power and energy of a plug the meter of an Outlet, measurements with no other home a
   Sensor. Configuration and diagnostic entities are ported when the Reeve device has a member for them. This step is a
   decision, not a translation.
3. **Translate** the entity descriptions into a table: key, member, unit, factor.
4. **Write the simulator** from the fixtures of the library's tests and of Home Assistant's tests. It speaks the protocol
   of the device over a real socket.
5. **Write the plugin.** The interval of the coordinator becomes the polling, a push library reports from its callback, and
   the config flow becomes fields, steps and discovery matchers of the manifest.
6. **Test** the mapping of values, the library against the simulator, and the plugin as Reeve asks it: start, every kind of
   device, every command, a wrong login, a device that is away and returns, a device of another maker. A stand-in for a
   class of the library is not accepted, because it hides where the library behaves differently.
7. **Document** what is ported in the README of the plugin. Add the plugin to the table in
   [README.md](README.md), its integration to [NOTICE](NOTICE) and a section to [CHANGELOG.md](CHANGELOG.md).

A plugin whose packages are all pure Python, or built for the stable ABI, says `"python": { "minimum": "3.14" }`. One with a
package built for each version lists the versions, `"python": { "versions": ["3.14", "3.15"] }`. `requires-python` in
`pyproject.toml` says the same. `pyright` runs in strict mode. When the library has no type
hints, the plugin turns off the four rules that report it, as `blebox` does.

### Licences

| Licence of a package in the lock | |
|---|---|
| MIT, BSD, Apache-2.0, PSF and other permissive ones | Allowed |
| MPL-2.0, LGPL | Allowed when the package is shipped with its source unchanged |
| GPL | Not allowed, also when only a part of a package is under it: that part is [left out](#building-a-package). The integration cannot be ported here, and nothing is copied or translated from the library |
| None stated | Look it up in the repository of the package before you go on |

The build tool writes the licence texts and the addresses of the sources into the package.

A compiled package often contains other libraries, and the table applies to them too. Read what `THIRD-PARTY-NOTICES.txt`
of the build says about each compiled package, put a licence text that is missing into `notices/<package>.txt`, and name
that file under `[tool.reeve.notices]` in `pyproject.toml` of every plugin with the package. Look again when the package
moves to another version.

### Following Home Assistant

The library of a port moves when Home Assistant moves its pin, not before: Home Assistant tests the two together. Whoever
moves it reads the commits to the integration since the one in `port.json`, ports what applies and writes the new commit
into `port.json`. Renovate leaves the library alone and updates the other packages in the lock.

`.github/workflows/upstream.yml` looks every Monday whether an integration changed on the `dev` branch since the commit in
`port.json`. It opens one issue for each such plugin, with the version of the library and the commits, and keeps it up to
date. The pull request that moves the port closes the issue.

## Proposing a change

Open a pull request against `main` and keep it to one topic. Update the documentation the change affects in the same pull
request, and add a line to the plugin's `Unreleased` section of `CHANGELOG.md` for a change users will notice.

## Releasing

1. Rename the section `## <plugin> Unreleased` in `CHANGELOG.md` to `## <plugin> X.Y.Z - YYYY-MM-DD` and merge it.
2. Push the tag `<plugin>/vX.Y.Z`, for example `blebox/v1.0.0`. It sets the version of the package; the `version` in the
   source manifest is not used. Push at most three release tags at once: GitHub starts no workflow for a push with more.

The release workflow (`.github/workflows/release.yml`) runs CI for that plugin and packs the build that CI tested. It signs
the package with the Reeve publisher key as `reeve`, pushes it to
`ghcr.io/reeve-iot/reeve-python-plugins/<plugin>:X.Y.Z` and creates a GitHub Release with the section of the changelog and
the package. A failed run can be started again: a version that is on ghcr.io is not pushed again.

Before the first release a maintainer creates the GitHub Environment `release` with the secret
`REEVE_PLUGIN_SIGNING_KEY`, which has no copy at the level of the repository, and a deployment rule that admits only the tags
`*/v*`. A tag ruleset restricts who may create such tags. After the first release of a plugin a maintainer makes its package
on ghcr.io public once, because no Reeve can pull a private one.
