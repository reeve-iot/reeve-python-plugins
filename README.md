# Python plugins for Reeve

Plugins for [Reeve](https://github.com/reeve-iot/reeve) that are written in Python. Most are ports of Home Assistant
integrations and keep the device library of the integration they come from.

| Plugin | Controls | Python |
|---|---|---|
| [`blebox`](plugins/blebox/README.md) | BleBox switches, covers, lights and sensors | 3.14 or later |
| [`wled`](plugins/wled/README.md) | LED strips and lamps with WLED | 3.14 and 3.15 |
| [`wiz`](plugins/wiz/README.md) | WiZ lights, plugs and fans | 3.14 or later |
| [`homewizard`](plugins/homewizard/README.md) | HomeWizard energy, water and battery meters and Energy Sockets | 3.14, 3.15 |
| [`webostv`](plugins/webostv/README.md) | LG TVs with webOS | 3.14 and 3.15 |
| [`fritzbox`](plugins/fritzbox/README.md) | The smart home devices of a FRITZ!Box: radiator controls, plugs, lamps, blinds, buttons and sensors | 3.14 and 3.15 |
| [`hue`](plugins/hue/README.md) | Philips Hue lights, rooms, scenes, plugs, buttons and sensors on a Hue Bridge | 3.14 and 3.15 |
| [`synology-dsm`](plugins/synology-dsm/README.md) | The load, temperature, volumes, disks and updates of a Synology NAS | 3.14 and 3.15 |
| [`shelly`](plugins/shelly/README.md) | Shelly relays, plugs, lights, covers, inputs, meters and sensors of generation 2 and later | 3.14 and 3.15 |
| [`roborock`](plugins/roborock/README.md) | Roborock robot vacuums, and the readings of its wet and dry vacuums, washing machines and dryers | 3.14 and 3.15 |

Every plugin has versions of its own, listed in the [changelog](CHANGELOG.md).

## Requirements

The plugins need Reeve 1.7.2 or later, which provides SDK 1.16.0. An older Reeve refuses to install them with
`sdk_too_old`, and a version that is installed already goes on running. With
`Repositories:CompatibilityEnforcement=Warn` such a Reeve installs them by hand all the same, but does not update to
them by itself. A plugin may then fail to start.

A plugin runs in a plugin pool whose setting Python gives it a version the plugin accepts.

## Contributing

[CONTRIBUTING.md](CONTRIBUTING.md) says how to build and test a plugin, how an integration is ported and how a release is
made.

## Licence

Apache-2.0. [NOTICE](NOTICE) names the integration each port is derived from. The package of a plugin contains
`THIRD-PARTY-NOTICES.txt` with the licences of the libraries in it.
