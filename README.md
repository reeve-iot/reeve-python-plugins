# Python plugins for Reeve

Plugins for [Reeve](https://github.com/reeve-iot/reeve) that are written in Python. Most are ports of Home Assistant
integrations and keep the device library of the integration they come from.

| Plugin | Ported | Not ported |
|---|---|---|
| `blebox` | Switches, covers with position and tilt, lights (on, off, brightness), sensors, leak and window sensors | Light colours and effects, climate, buttons, firmware updates |

A plugin runs in a pool whose setting Python gives it a version that its `reeve-python.json` accepts.

## How a port is made

1. Pin the device library of the integration's `manifest.json`, and every package it needs, in `packages.lock.json`, each
   with the address and the SHA-256 of its pure Python wheel. Such a build fits every platform.
2. Translate the entity descriptions into `devices.py`: keys and units become members of a Reeve device.
3. Join the entities of one physical device into as few Reeve devices as its use needs. This step is a decision, not a
   translation.
4. Turn the coordinator's interval into the polling loop of `main.py`, and the config flow into the fields of
   `reeve-plugin.json`.

## Build and test

```bash
python3 tools/build.py blebox --sdk ../reeve-sdk --launcher <directory of build-launcher.sh> --out build
PYTHONPATH=build/blebox/linux-x64/packages python3 -m unittest discover -s plugins/blebox/tests
```

`tools/build.py` downloads the wheels of `packages.lock.json` from PyPI, checks their hashes and unpacks them into the build.
The tests use those packages and simulated devices.
