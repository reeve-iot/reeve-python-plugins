# Changelog

All notable changes to the plugins are documented in this file. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

Every plugin has versions of its own. A release has a section `## <plugin> X.Y.Z - YYYY-MM-DD`, and what is not released
yet is under `## <plugin> Unreleased`.

## blebox Unreleased

### Added

- The plugin for BleBox devices: switches, covers with position and tilt, lights (on, off and brightness), sensors, leak
  and window sensors, over the local network. It needs a Reeve host with SDK 1.15.0 support and a plugin pool with
  Python 3.14 or later.

## wled Unreleased

### Added

- The plugin for LED strips and lamps with WLED 0.14 or later: power, brightness, colours, white, colour temperature,
  effects, transitions and segments, and temperature and humidity sensors at the device, over the local network. Changes
  at the device show at once. It needs a Reeve host with SDK 1.15.0 support and a plugin pool with Python 3.14 or 3.15.

## wiz Unreleased

### Added

- The plugin for WiZ devices: lights with color, color temperature and scenes, plugs with their power, ceiling fans and
  the motion sensors paired with them, over the local network. It needs a Reeve host with SDK 1.15.0 support and a plugin
  pool with Python 3.14 or later.

## homewizard Unreleased

### Added

- The plugin for HomeWizard devices: P1 meter with the gas, water and heat meters behind it, kWh meter, Energy Socket,
  Watermeter and Plug-In Battery, over the local network. A device with API v2 is paired with its button. It needs a
  Reeve host with SDK 1.15.0 support and a plugin pool with Python 3.14 or 3.15.

## webostv Unreleased

### Added

- The plugin for LG TVs with webOS: power, volume, mute, apps and inputs as sources, playback and the channel of live
  TV, over the local network. Changes at the TV show at once. The TV is paired on its screen, and switching it on uses
  Wake-on-LAN. It needs a Reeve host with SDK 1.15.0 support and a plugin pool with Python 3.14 or 3.15.

## fritzbox Unreleased

### Added

- The plugin for the smart home devices of a FRITZ!Box: radiator controls, plugs with their power, lamps with colour and
  colour temperature, blinds, buttons, sensors, groups and routines, over the local network. It needs a Reeve host with
  SDK 1.15.0 support and a plugin pool with Python 3.14 or 3.15.

## androidtv-remote Unreleased

### Added

- The plugin for TVs and streaming players with Android TV or Google TV: power, volume, mute, the current app, starting
  apps and playback, over the local network. A TV is paired with a code on its screen, and changes at the TV show at
  once. It needs a Reeve host with SDK 1.15.0 support and a plugin pool with Python 3.14 or 3.15.

## hue Unreleased

### Added

- The plugin for the Philips Hue Bridge with API v2: lights, rooms and zones with their scenes, plugs, buttons and dials,
  and motion, temperature, light, contact and tamper sensors, over the local network. Changes show at once. The bridge
  is paired with its button. It needs a Reeve host with SDK 1.15.0 support and a plugin pool with Python 3.14 or 3.15.

## synology-dsm Unreleased

### Added

- The plugin for a Synology NAS with DSM: load, memory, network, temperature, Security Advisor and updates of the NAS,
  its volumes and disks with their state and use, and restarting and shutting it down, over the local network. A user
  with two-factor authentication enters a code once. It needs a Reeve host with SDK 1.15.0 support and a plugin pool
  with Python 3.14 or 3.15.

## shelly Unreleased

### Added

- The plugin for Shelly devices of generation 2 and later: relays and plugs with their power, lights with colour and
  colour temperature, covers with position and tilt, buttons, energy meters and sensors, over the local network. Changes
  at the device show at once. Devices that sleep on a battery are not supported. It needs a Reeve host with SDK 1.15.0
  support and a plugin pool with Python 3.14 or 3.15.
