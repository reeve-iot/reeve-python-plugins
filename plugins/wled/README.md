# WLED

Controls LED strips and lamps that run [WLED](https://kno.wled.ge) directly over the home network, without the cloud.
One instance of the plugin is one WLED device. The device reports each change at once over a WebSocket. While there is
none, the plugin asks for the state every 10 seconds and tries the WebSocket again.

It is a port of the Home Assistant integration `wled` and uses the same library,
[`wled`](https://github.com/frenck/python-wled). The device needs WLED 0.14 or later.

The [requirements](../../README.md#requirements) say which version of Reeve the plugin needs.

## Configuration

| Field | |
|---|---|
| Address | The IP address or name of the device, without a port: WLED answers at port 80 |

Reeve suggests the plugin for a device that its mDNS discovery finds, and enters the address.

## Devices

| WLED device | Devices in Reeve |
|---|---|
| With one segment | One light with everything |
| With several segments | One light for the whole with power, brightness, transition and music mode, and one per segment |
| With a temperature or humidity sensor | A sensor for each |

The light for the whole stays the same device when segments are added or removed. The brightness and power of a segment
are its own: it is dark while the whole is off, although it says that it is on.

## What is ported

| Member of a light | WLED |
|---|---|
| Power, brightness | Those of the device, and of the segment |
| Colour | The first colour, with the white channel for LEDs that have one |
| Colour temperature | 2000 to 6535 K. It is shown as full white |
| Colour mode | For LEDs with colours and a colour temperature: which of the two is shown |
| Effect, effect speed | Of the segment. The effect `Solid` is the plain colour |
| Transition | With another value, for that change only. Alone, the setting of the device |
| Music mode | The AudioReactive usermod, for a device that has it |

| Sensor | Usermod |
|---|---|
| Temperature | Temperature, for example a DS18B20 |
| Temperature and humidity | SHT |

Not ported: presets, playlists, palettes, the second and third colour, warm and cold white apart, effect intensity,
reverse and freeze, the nightlight, sync, live data, the estimated current, other measurements of the device itself,
restart and firmware updates.
