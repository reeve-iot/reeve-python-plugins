# BleBox

Controls BleBox devices directly over the home network, without the cloud. One instance of the plugin is one BleBox
device, which it asks for its state every 5 seconds.

It is a port of the Home Assistant integration `blebox` and uses the same library,
[`blebox-uniapi`](https://github.com/blebox/blebox_uniapi).

The [requirements](../../README.md#requirements) say which version of Reeve the plugin needs.

## Configuration

| Field | |
|---|---|
| Address | The IP address or name of the device |
| Port | 80 unless the device uses another one |
| User name, Password | Only for a device that asks for them |

## What is ported

| Ported | Not ported |
|---|---|
| Switches | Light colours and effects |
| Covers with position and tilt | Climate |
| Lights: on, off, brightness | Buttons |
| Sensors, leak and window sensors | Firmware updates |

The relays of one box are the channels of one switch. The measurements of a box share a sensor, unless it measures the
same thing twice.
