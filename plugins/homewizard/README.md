# HomeWizard

Reads HomeWizard meters and switches Energy Sockets directly over the home network, without the cloud. One instance of
the plugin is one HomeWizard device, which it asks for its values every 5 seconds.

It is a port of the Home Assistant integration `homewizard` and uses the same library,
[`python-homewizard-energy`](https://github.com/homewizard/python-homewizard-energy).

The [requirements](../../README.md#requirements) say which version of Reeve the plugin needs.

## Configuration

Enter the IP address or name of the device. What happens next depends on the device:

- **API v2**: the plugin asks you to press the button on the device, which then gives it a token. The connection is
  HTTPS, and only a certificate that HomeWizard issued is accepted.
- **API v1**: there is no token and the connection is plain HTTP. Turn on the local API in the settings of the device in
  the HomeWizard Energy app first.

When a device does not accept its token any more, Reeve shows a problem whose repair pairs the device again. A device
that was added with API v1 and has API v2 since an update is paired when you edit its configuration.

## What is ported

| HomeWizard | Reeve |
|---|---|
| P1 meter, kWh meter | A sensor with power, imported energy, voltage and current. Power is negative while you export. |
| Exported energy | A sensor of its own, "… export", from the first exported energy on |
| Three phases | A sensor for each phase with power, voltage and current |
| Gas, water and warm water meter behind a P1 meter | A sensor for each, with the volume as a property |
| Heat meter behind a P1 meter | A sensor with energy |
| Energy Socket | An outlet with its switch, child lock, power, energy, voltage and current |
| Watermeter | A sensor with flow, and the volume as a property |
| Plug-In Battery | A sensor with battery level, power, energy, voltage and current |

An Energy Socket whose child lock is on cannot be switched.

Not ported: tariffs, apparent and reactive power, power factor, frequency, voltage sags and swells, power failures,
average and peak demand, Wi-Fi strength, uptime, battery cycles, the mode of a battery group, the brightness of the
status light, the cloud connection and the identify button.
