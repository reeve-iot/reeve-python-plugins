# Changelog

All notable changes to the plugins are documented in this file. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

Every plugin has versions of its own. A release has a section `## <plugin> X.Y.Z - YYYY-MM-DD`, and what is not released
yet is under `## <plugin> Unreleased`.

## roborock 1.0.0 - 2026-12-28

### Added

- The plugin for the devices of a Roborock account: robot vacuums with their rooms, fan speed, mop settings, errors and
  consumables, and the readings of wet and dry vacuums, washing machines and dryers. Most vacuums are asked over the
  local network, the other devices through the cloud of Roborock, whose interface is unofficial. The latter are also the
  vacuums of the series Q7 and Q10. The account is signed in with a code from an e-mail. It needs Reeve 1.7.2 or later,
  which provides SDK 1.16.0, with its egress proxy, through which the plugin reaches the cloud, and a plugin pool with
  Python 3.14 or 3.15.

## blebox Unreleased

### Changed

- The plugin needs Reeve 1.7.2 or later, which provides SDK 1.16.0. An older Reeve refuses the update and goes on with
  the version it has, except for an installation by hand with `Repositories:CompatibilityEnforcement=Warn`.

## wled Unreleased

### Changed

- The plugin needs Reeve 1.7.2 or later, which provides SDK 1.16.0. An older Reeve refuses the update and goes on with
  the version it has, except for an installation by hand with `Repositories:CompatibilityEnforcement=Warn`.

## wiz Unreleased

### Changed

- The plugin needs Reeve 1.7.2 or later, which provides SDK 1.16.0. An older Reeve refuses the update and goes on with
  the version it has, except for an installation by hand with `Repositories:CompatibilityEnforcement=Warn`.

## homewizard Unreleased

### Changed

- The plugin needs Reeve 1.7.2 or later, which provides SDK 1.16.0. An older Reeve refuses the update and goes on with
  the version it has, except for an installation by hand with `Repositories:CompatibilityEnforcement=Warn`.

## webostv 1.1.0 - 2026-12-28

### Changed

- The plugin needs Reeve 1.7.2 or later, which provides SDK 1.16.0. An older Reeve refuses the update and goes on with
  the version it has, except for an installation by hand with `Repositories:CompatibilityEnforcement=Warn`.
- The plugin remembers the certificate of the TV at the pairing, or at the first connection of an instance that exists
  already, and sends the key only to a TV that has it. A TV with a new certificate is paired again with the repair.
- A TV without encryption needs the new option **Allow a TV without encryption**. An instance that uses such a TV
  already goes on, and its health asks for the choice.

## fritzbox Unreleased

### Changed

- The plugin needs Reeve 1.7.2 or later, which provides SDK 1.16.0. An older Reeve refuses the update and goes on with
  the version it has, except for an installation by hand with `Repositories:CompatibilityEnforcement=Warn`.
- With `https://` and the check of the certificate off, the plugin remembers the certificate of the box at the setup, or
  at the first connection of an instance that exists already, and signs in to no other device. By
  itself it accepts only the renewal of a certificate that a public authority signed. A repair confirms any other new
  certificate. The connection then uses no proxy.
- A name of the box with an address that does not answer no longer keeps the plugin from the other addresses.

## hue Unreleased

### Changed

- The plugin needs Reeve 1.7.2 or later, which provides SDK 1.16.0. An older Reeve refuses the update and goes on with
  the version it has, except for an installation by hand with `Repositories:CompatibilityEnforcement=Warn`.

## synology-dsm Unreleased

### Changed

- The plugin needs Reeve 1.7.2 or later, which provides SDK 1.16.0. An older Reeve refuses the update and goes on with
  the version it has, except for an installation by hand with `Repositories:CompatibilityEnforcement=Warn`.
- With the check of the certificate off, the plugin remembers the certificate of the NAS at the setup, or at the first
  connection of an instance that exists already, and sends the password to no other device. By itself it accepts
  only the renewal of a certificate that a public authority signed. A repair confirms any other new certificate.
- The login follows no redirect to another address.

## shelly Unreleased

### Changed

- The plugin needs Reeve 1.7.2 or later, which provides SDK 1.16.0. An older Reeve refuses the update and goes on with
  the version it has, except for an installation by hand with `Repositories:CompatibilityEnforcement=Warn`.

## webostv 1.0.1 - 2026-12-26

### Fixed

- The setup can go back and be cancelled while the TV asks on its screen, which takes the question away.

## blebox 1.0.0 - 2026-12-26

### Added

- The plugin for BleBox devices: switches, covers with position and tilt, lights (on, off and brightness), sensors, leak
  and window sensors, over the local network. It needs a Reeve host with SDK 1.15.0 support and a plugin pool with
  Python 3.14 or later.

## wled 1.0.0 - 2026-12-26

### Added

- The plugin for LED strips and lamps with WLED 0.14 or later: power, brightness, colours, white, colour temperature,
  effects, transitions and segments, and temperature and humidity sensors at the device, over the local network. Changes
  at the device show at once. It needs a Reeve host with SDK 1.15.0 support and a plugin pool with Python 3.14 or 3.15.

## wiz 1.0.0 - 2026-12-26

### Added

- The plugin for WiZ devices: lights with color, color temperature and scenes, plugs with their power, ceiling fans and
  the motion sensors paired with them, over the local network. It needs a Reeve host with SDK 1.15.0 support and a plugin
  pool with Python 3.14 or later.

## homewizard 1.0.0 - 2026-12-26

### Added

- The plugin for HomeWizard devices: P1 meter with the gas, water and heat meters behind it, kWh meter, Energy Socket,
  Watermeter and Plug-In Battery, over the local network. A device with API v2 is paired with its button. It needs a
  Reeve host with SDK 1.15.0 support and a plugin pool with Python 3.14 or 3.15.

## webostv 1.0.0 - 2026-12-26

### Added

- The plugin for LG TVs with webOS: power, volume, mute, apps and inputs as sources, playback and the channel of live
  TV, over the local network. Changes at the TV show at once. The TV is paired on its screen, and switching it on uses
  Wake-on-LAN. It needs a Reeve host with SDK 1.15.0 support and a plugin pool with Python 3.14 or 3.15.

## fritzbox 1.0.0 - 2026-12-26

### Added

- The plugin for the smart home devices of a FRITZ!Box: radiator controls, plugs with their power, lamps with colour and
  colour temperature, blinds, buttons, sensors, groups and routines, over the local network. It needs a Reeve host with
  SDK 1.15.0 support and a plugin pool with Python 3.14 or 3.15.

## hue 1.0.0 - 2026-12-26

### Added

- The plugin for the Philips Hue Bridge with API v2: lights, rooms and zones with their scenes, plugs, buttons and dials,
  and motion, temperature, light, contact and tamper sensors, over the local network. Changes show at once. The bridge
  is paired with its button. It needs a Reeve host with SDK 1.15.0 support and a plugin pool with Python 3.14 or 3.15.

## synology-dsm 1.0.0 - 2026-12-26

### Added

- The plugin for a Synology NAS with DSM: load, memory, network, temperature, Security Advisor and updates of the NAS,
  its volumes and disks with their state and use, and restarting and shutting it down, over the local network. A user
  with two-factor authentication enters a code once. It needs a Reeve host with SDK 1.15.0 support and a plugin pool
  with Python 3.14 or 3.15.

## shelly 1.0.0 - 2026-12-26

### Added

- The plugin for Shelly devices of generation 2 and later: relays and plugs with their power, lights with colour and
  colour temperature, covers with position and tilt, buttons, energy meters and sensors, over the local network. Changes
  at the device show at once. Devices that sleep on a battery are not supported. It needs a Reeve host with SDK 1.15.0
  support and a plugin pool with Python 3.14 or 3.15.
